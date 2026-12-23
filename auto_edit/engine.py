"""
Headless engine facade over the canonical pipeline (ralph.sh + pipeline.py +
workspace.py).

This is the single, UI-agnostic entry point a desktop/web frontend drives:
list the library, read a workspace's status, start an edit, resume a stage, and
subscribe to live progress events. It reuses the exact same state machine and
ralph.sh invocation the CLI and MCP server use — it does not reimplement the
pipeline. The legacy Flask `web_app.py` predates this and is left untouched.

Nothing here imports a web framework; `api.py` layers HTTP/SSE on top.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from queue import Queue
from typing import Callable, Iterator

from auto_edit import agents
from auto_edit import pipeline as pl
from auto_edit import retention as ret
from auto_edit.chapters import description_with_chapters
from auto_edit import shell
from auto_edit import shorts as sh
from auto_edit.publish import instagram as ig
from auto_edit.publish import youtube as yt
from auto_edit.workspace import init_workspace, workspace_root

# ── Paths ─────────────────────────────────────────────────────────────────────


def repo_root() -> Path:
    env = os.environ.get("AUTO_EDIT_REPO_ROOT")
    if env:
        return Path(env).resolve()
    return Path(__file__).resolve().parent.parent


def ralph_path() -> Path:
    return repo_root() / "ralph.sh"


def library_root() -> Path:
    """Directory holding per-video workspaces (same one the CLI writes to)."""
    return workspace_root()


def default_inbox() -> Path:
    """The inbox when none was chosen: <workspace root>/input, next to output/.
    Created, so the app works without anyone setting folders."""
    folder = (library_root() / "input").resolve()
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass  # the screens say it doesn't exist; a folder can still be chosen
    return folder


def ensure_default_folders() -> None:
    """The input and output folders the app works with out of the box."""
    default_inbox()
    try:
        (library_root() / "output").mkdir(parents=True, exist_ok=True)
    except OSError:
        pass


def inbox_root() -> Path:
    """The inbox: where the app's video picker opens (and what `plan ingest`
    reads through AUTO_EDIT_INBOX). Chosen in Configurações, else default_inbox()."""
    from auto_edit import settings

    chosen = settings.env_from_settings().get("AUTO_EDIT_INBOX")  # as saved now; a set variable wins
    return Path(chosen).expanduser() if chosen else default_inbox()


VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v", ".mts", ".m2ts"}


def browse(directory: str | None = None) -> dict:
    """List sub-folders and video files of a directory — feeds the file picker.

    Defaults to the inbox. Read-only and video-only: it never walks recursively
    and never reports files the pipeline could not open anyway.
    """
    root = Path(directory).expanduser() if directory else inbox_root()
    try:
        root = root.resolve()
    except OSError:
        return {"dir": str(root), "parent": None, "exists": False, "dirs": [], "videos": []}

    if not root.is_dir():
        return {"dir": str(root), "parent": str(root.parent), "exists": False, "dirs": [], "videos": []}

    dirs: list[dict] = []
    videos: list[dict] = []
    try:
        entries = list(root.iterdir())
    except OSError:
        entries = []
    for entry in entries:
        try:
            if entry.is_dir():
                if not entry.name.startswith("."):
                    dirs.append({"name": entry.name, "path": str(entry)})
            elif entry.suffix.lower() in VIDEO_EXTS:
                videos.append(_video_entry(entry))
        except OSError:
            continue

    dirs.sort(key=lambda d: d["name"].lower())
    videos.sort(key=lambda v: v["modified"], reverse=True)
    parent = str(root.parent) if root.parent != root else None
    return {"dir": str(root), "parent": parent, "exists": True, "dirs": dirs, "videos": videos}


def _video_entry(path: Path) -> dict:
    stat = path.stat()
    return {
        "name": path.name,
        "path": str(path),
        "size": stat.st_size,
        "modified": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
    }


def video_file(path: str | None) -> dict | None:
    """A video picked or dropped in "new edit", as the card shows it.

    None when the path isn't a file the pipeline can open (missing, a folder,
    or not a video extension).
    """
    if not path:
        return None
    p = Path(path).expanduser()
    if p.suffix.lower() not in VIDEO_EXTS:
        return None
    try:
        return _video_entry(p) if p.is_file() else None
    except OSError:
        return None



# ── Status derivation ─────────────────────────────────────────────────────────


def overall_status(
    pipeline: dict, active: bool = False, failed: bool = False, queued: bool = False,
    alive: bool | None = None,
) -> str:
    """Collapse a pipeline.json into one status: running | done | failed | queued | idle.

    `active` is True while the engine has a live job for this workspace — the
    pipeline.json alone can't tell "paused between runs" from "in progress".
    `failed` is True when the last job for it died: a run that blows up before
    ralph marks a stage would otherwise read as a calm "idle". `queued` is True
    while it waits its turn behind another job (shorts are cut one at a time).
    """
    stages = pipeline.get("stages", {})
    if pipeline.get("current_stage") == "done":
        return "done"
    if failed or any(s.get("status") == "failed" for s in stages.values()):
        return "failed"
    if active:
        return "running"
    if any(s.get("status") == "running" for s in stages.values()):
        # pipeline.json says running, but nothing runs it (the process died
        # with an old engine, the app, or the machine): it is not running.
        return "interrupted" if alive is False else "running"
    if queued:
        return "queued"
    return "idle"


def _output_file(ws: Path, pipeline: dict) -> Path | None:
    """The finalized output for a done workspace, if present on disk.

    Absolute: the library root is usually relative ("workspace"), and the app
    shows this path to the person, who needs to find the file.
    """
    candidate = pl.delivered_dir(ws, pipeline) / f"{pipeline.get('video_name', ws.name)}_final.mp4"
    return candidate.resolve() if candidate.exists() else None


def _read_json(path: Path) -> dict | list | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


# ── Read models ───────────────────────────────────────────────────────────────


def _title(ws: Path) -> str | None:
    """The video's real name for the library: the title the metadata stage
    wrote (YouTube title for a long, short title for a short)."""
    metadata = _read_json(ws / "metadata.json")
    if not isinstance(metadata, dict):
        return None
    return (metadata.get("youtube_title") or metadata.get("short_title") or "").strip() or None


def _thumbnail_file(ws: Path, pipeline: dict) -> Path | None:
    name = pipeline.get("video_name", ws.name)
    candidate = pl.delivered_dir(ws, pipeline) / f"{name}_thumbnail.png"
    return candidate if candidate.is_file() else None


def summarize(
    ws: Path, active: bool = False, failed: bool = False, queued: bool = False,
    alive: bool | None = None,
) -> dict:
    """One-line summary of a workspace for the library list."""
    p = pl.load(ws)
    tokens = (p.get("token_stats") or {}).get("total_estimated_tokens")
    out = _output_file(ws, p)
    return {
        "id": ws.name,
        "name": p.get("name"),  # the edit's own name, when given (else the screens fall back)
        "video_name": p.get("video_name", ws.name),
        "video_path": p.get("video_path"),
        "type": p.get("type"),
        "language": p.get("language"),
        "current_stage": p.get("current_stage"),
        "status": overall_status(p, active=active, failed=failed, queued=queued, alive=alive),
        "derived_from": Path(p["derived_from"]).name if p.get("derived_from") else None,
        "title": _title(ws),
        "context": p.get("context"),
        "has_thumbnail": _thumbnail_file(ws, p) is not None,
        "iteration": p.get("iteration"),
        "max_iterations": p.get("max_iterations"),
        "plan_id": p.get("plan_id"),
        "created_at": p.get("created_at"),
        "stages": {name: info.get("status") for name, info in p.get("stages", {}).items()},
        "estimated_tokens": tokens,
        "output": str(out) if out else None,
        "published": _published(ws),
    }


def _published(ws: Path) -> dict | None:
    """The last send to YouTube still there (publish.json), for "Publicado" in
    Edições. Read from the record (one cheap read per video); the deleted ones
    get marked when Edições or the Resultado card asks YouTube."""
    sent = yt.on_youtube(yt.read_record(ws).get("youtube", []))
    if not sent:
        return None
    last = sent[-1]
    return {
        "privacy": last.get("privacy"),
        "publish_at": last.get("publish_at"),
        "published_at": last.get("published_at"),
        "count": len(sent),
    }


def list_library(
    active_ids: set[str] | None = None,
    failed_ids: set[str] | None = None,
    queued_ids: set[str] | None = None,
) -> list[dict]:
    """Every workspace under the library root, newest first."""
    active_ids = active_ids or set()
    failed_ids = failed_ids or set()
    queued_ids = queued_ids or set()
    root = library_root()
    if not root.is_dir():
        return []
    items: list[dict] = []
    live = live_ralph_workspaces()
    for pj in root.glob("*/pipeline.json"):
        ws = pj.parent
        try:
            items.append(
                summarize(
                    ws,
                    active=ws.name in active_ids,
                    failed=ws.name in failed_ids,
                    queued=ws.name in queued_ids,
                    alive=None if live is None else ws.name in live,
                )
            )
        except (FileNotFoundError, ValueError):
            continue
    items.sort(key=lambda d: d.get("created_at") or "", reverse=True)
    return items


def detail(
    video_id: str, active: bool = False, failed: bool = False, queued: bool = False
) -> dict | None:
    """Full status for one workspace, plus plan/metadata summaries when present."""
    ws = library_root() / video_id
    if not (ws / "pipeline.json").exists():
        return None
    p = pl.load(ws)
    live = live_ralph_workspaces()
    data = summarize(
        ws, active=active, failed=failed, queued=queued,
        alive=None if live is None else ws.name in live,
    )
    data["context"] = p.get("context")
    data["stage_detail"] = p.get("stages", {})
    data["token_stats"] = p.get("token_stats")

    reviewed = _read_json(ws / "reviewed_plan.json")
    if isinstance(reviewed, dict):
        segs = reviewed.get("kept_segments") or []
        data["plan"] = {
            "kept_segments": len(segs),
            "dropped_blocks": reviewed.get("dropped_blocks"),
        }

    metadata = _read_json(ws / "metadata.json")
    if isinstance(metadata, dict):
        data["metadata"] = metadata

    return data


# ── Finished artifacts ────────────────────────────────────────────────────────

# What `pipeline.finalize()` drops in the output folder, by kind.
ARTIFACT_SUFFIXES = {
    "video": "_final.mp4",
    "thumbnail": "_thumbnail.png",
    # the B/C variations for YouTube's Testar e comparar (auto_edit/thumb_variants.py)
    "thumbnail_b": "_thumbnail_b.png",
    "thumbnail_c": "_thumbnail_c.png",
    "captions": ".srt",
    "notes": ".txt",
}
ARTIFACT_MIME = {
    "video": "video/mp4",
    "thumbnail": "image/png",
    "thumbnail_b": "image/png",
    "thumbnail_c": "image/png",
    "captions": "text/plain; charset=utf-8",
    "notes": "text/plain; charset=utf-8",
}


def artifact_path(video_id: str, kind: str) -> Path | None:
    """Absolute path of one finished artifact, or None when it isn't there.

    Only the known kinds (ARTIFACT_SUFFIXES) resolve, and only from the folder this
    workspace delivered to — this is what the API serves to the player. `source`
    is the workspace's own recording (its `video_path`), nothing else.
    """
    ws = library_root() / video_id
    if kind == "source":  # the recording itself: Revisar cortes plays a segment of it
        if not (ws / "pipeline.json").exists():
            return None
        src = pl.load(ws).get("video_path")
        path = Path(str(src)).expanduser().resolve() if src else None
        return path if path is not None and path.is_file() else None
    suffix = ARTIFACT_SUFFIXES.get(kind)
    if suffix is None:
        return None
    if not (ws / "pipeline.json").exists():
        return None
    p = pl.load(ws)
    name = p.get("video_name", video_id)
    # Absolute: the library root is usually relative ("workspace"), and Flask's
    # send_file resolves a relative path against the package, not the cwd.
    candidate = (pl.delivered_dir(ws, p) / f"{name}{suffix}").resolve()
    return candidate if candidate.is_file() else None


def delete_video(video_id: str) -> dict:
    """Remove a video from the library: its workspace and its delivered files
    in its output folder. The source video is never touched. Stop it first (Jobs.stop).

    FileNotFoundError for an unknown id or one that points outside the library.
    """
    root = library_root().resolve()
    ws = (root / video_id).resolve()
    if ws.parent != root or not (ws / "pipeline.json").is_file():
        raise FileNotFoundError(f"no workspace for: {video_id}")
    p = pl.load(ws)
    name = p.get("video_name", video_id)
    out_dir = pl.delivered_dir(ws, p).resolve()

    def same_files(other: Path) -> bool:
        q = pl.load(other)
        return q.get("video_name", other.name) == name and pl.delivered_dir(other, q).resolve() == out_dir

    # Another workspace with the same name delivered to the same files.
    shared = any(pj.parent != ws and same_files(pj.parent) for pj in root.glob("*/pipeline.json"))
    removed: list[str] = []
    if not shared:
        for suffix in ARTIFACT_SUFFIXES.values():
            out = out_dir / f"{name}{suffix}"
            if out.is_file():
                out.unlink()
                removed.append(str(out))
    shutil.rmtree(ws)
    removed.append(str(ws))
    return {"id": video_id, "removed": removed}


def _short_workspace(video_id: str) -> tuple[Path, dict]:
    """(workspace, pipeline) of a short; FileNotFoundError / ValueError otherwise."""
    ws = library_root() / video_id
    if not (ws / "pipeline.json").exists():
        raise FileNotFoundError(f"workspace não encontrado: {video_id}")
    p = pl.load(ws)
    if p.get("type") != "short":
        raise ValueError("só o short tem legenda queimada")
    return ws, p


def _adjust_of(p: dict) -> dict:
    from auto_edit import caption_style as cs

    saved = p.get("caption_style")
    saved = saved if isinstance(saved, dict) else {}
    return {k: saved[k] for k in cs.ADJUST_KEYS if k in saved}


def video_captions(video_id: str) -> dict:
    """The caption look a short will be burned with, plus its own adjust."""
    from auto_edit import caption_style as cs

    ws, p = _short_workspace(video_id)
    fast = (ws / "edited_video.mp4").is_file()
    source = str(p.get("video_path") or "")
    return {
        "captions": cs.resolve(p),
        "adjust": _adjust_of(p),
        "fast": fast,
        # Without the cut, regravar re-runs execute from the original video.
        "source_ok": fast or (bool(source) and Path(source).is_file()),
        "video_path": source,
    }


def save_video_captions(video_id: str, body: dict) -> dict:
    """Save the per-video adjust (position/offset/size/hidden) only.

    A key present in `body` gets its validated value; an absent key keeps its
    previous adjust. Legacy `caption_style` keys (font_size...) are preserved.
    """
    from auto_edit import caption_style as cs

    ws, p = _short_workspace(video_id)
    body = body if isinstance(body, dict) else {}
    valid = cs.validate(body)
    saved = p.get("caption_style")
    saved = dict(saved) if isinstance(saved, dict) else {}
    for k in cs.ADJUST_KEYS:
        if k in body:
            saved[k] = valid[k]
    p["caption_style"] = saved
    pl.save(ws, p)
    return video_captions(video_id)


def video_caption_preview(video_id: str, adjust: dict) -> bytes:
    """PNG of the caption over a frame of this short, with `adjust` applied
    on top of what is saved. StyleError when the render isn't possible."""
    from auto_edit import caption_render, caption_style as cs, styles

    ws, p = _short_workspace(video_id)
    adjust = adjust if isinstance(adjust, dict) else {}
    valid = cs.validate(adjust)
    saved = p.get("caption_style")
    saved = dict(saved) if isinstance(saved, dict) else {}
    saved.update({k: valid[k] for k in cs.ADJUST_KEYS if k in adjust})
    captions = cs.resolve({**p, "caption_style": saved})
    try:
        caption_render.resolve_ffmpeg()
    except RuntimeError as exc:
        raise styles.StyleError("ffmpeg sem libass: a prévia da legenda precisa do filtro subtitles") from exc
    edited = ws / "edited_video.mp4"
    # O quadro é do próprio vídeo: o editado, senão o original (mesmo
    # enquadramento); só sem nenhum dos dois cai no da biblioteca.
    source = None
    if edited.is_file():
        source = edited
    else:
        orig = Path(str(p.get("video_path") or ""))
        if p.get("video_path") and orig.is_file():
            source = orig
    frame = styles.preview_frame_vertical(source)
    try:
        return caption_render.render_preview(captions, frame, styles.CAPTION_W, styles.CAPTION_H)
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        raise styles.StyleError(f"falhou ao desenhar a prévia: {exc}") from exc


def open_artifact(
    video_id: str,
    kind: str,
    *,
    reveal: bool = False,
    run: Callable[..., object] = subprocess.Popen,
) -> Path | None:
    """Open a finished artifact with the OS: its default app, or the file
    manager with the file selected (`reveal`). None when it isn't there.

    The engine runs on the user's own machine, so this is how a frontend gets
    a file onto the screen — a webview (Tauri) won't follow a download link.
    `kind="source"` is the recording the edit started from.
    """
    path = source_path(video_id) if kind == "source" else artifact_path(video_id, kind)
    if path is None:
        return None
    os_open(path, reveal, run)
    return path


def source_path(video_id: str) -> Path | None:
    """The video this workspace was edited from, when it is still on disk."""
    ws = library_root() / video_id
    if not (ws / "pipeline.json").exists():
        return None
    source = pl.load(ws).get("video_path")
    path = Path(source).resolve() if source else None
    return path if path and path.is_file() else None


def os_open(path: Path, reveal: bool = False, run: Callable[..., object] = subprocess.Popen) -> None:
    """Open a file with the OS (its default app), or show it selected in the
    file manager (`reveal`)."""
    if sys.platform == "darwin":
        cmd = ["open", "-R", str(path)] if reveal else ["open", str(path)]
    elif sys.platform == "win32":
        # A command line, not a list: with a space in the path, a list quotes
        # the whole `"/select,D:\a b\x.mp4"`, which Explorer ignores (it opens
        # Documents). It wants only the path quoted. Windows paths can't hold ".
        cmd = f'explorer /select,"{path}"' if reveal else ["cmd", "/c", "start", "", str(path)]
    else:  # no portable "select in folder" on Linux: open the folder instead
        cmd = ["xdg-open", str(path.parent if reveal else path)]
    run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def recordings_view(library: list[dict]) -> dict:
    """The Biblioteca: the recordings in the inbox, each with the edits made
    from it (newest first), matched by the source video path."""
    from auto_edit import recordings

    edits: dict[str, list[dict]] = {}
    for v in sorted(library, key=lambda v: v.get("created_at") or "", reverse=True):
        key = recordings.source_key(v.get("video_path"))
        if key:
            edits.setdefault(key, []).append(
                {"id": v["id"], "name": v.get("name") or v.get("title"), "status": v.get("status")}
            )
    return recordings.listing(inbox_root(), edits)


def recording_thumbnail(path: str) -> Path | None:
    """A recording's thumbnail — only for a video inside the inbox, so this
    never becomes a way to read any file on the machine."""
    from auto_edit import recordings

    if not path:
        return None
    try:
        p = Path(path).resolve()
        inbox = inbox_root().resolve()
    except OSError:
        return None
    if p.suffix.lower() not in recordings.VIDEO_EXTS or inbox not in p.parents or not p.is_file():
        return None
    return recordings.thumbnail(p)


FOLDERS = ("inbox", "output")


def folders() -> dict:
    """The folders Configurações shows, as the pipeline will use them now:
    the inbox (where recordings are) and where finished videos go. `custom`
    is False when nothing was chosen and the default applies."""
    from auto_edit import settings

    env = settings.env_from_settings()  # settings as saved now; a set variable wins
    inbox = env.get("AUTO_EDIT_INBOX")
    output = env.get("AUTO_EDIT_OUTPUT")
    inbox_path = (Path(inbox).expanduser() if inbox else default_inbox()).resolve()
    output_path = Path(output).expanduser() if output else (library_root() / "output").resolve()
    return {
        # exists: a chosen folder can be deleted later — the screen says so.
        # The output folder is created when missing (finalize writes there).
        "inbox": {"path": str(inbox_path), "custom": bool(inbox), "exists": inbox_path.is_dir()},
        "output": {"path": str(output_path), "custom": bool(output), "exists": True},
    }


def open_folder(which: str, *, run: Callable[..., object] = subprocess.Popen) -> Path | None:
    """Show one of FOLDERS in the file manager. Only those two, never a path
    from the request: opening an arbitrary path would run it. None when it
    doesn't exist (the output folder is created, it's where finalize writes)."""
    if which not in FOLDERS:
        return None
    path = Path(folders()[which]["path"])
    if which == "output":
        path.mkdir(parents=True, exist_ok=True)
    if not path.is_dir():
        return None
    os_open(path, run=run)
    return path


def downloads_dir() -> Path:
    """Where an exported file goes: ~/Downloads, or the home without one."""
    d = Path.home() / "Downloads"
    return d if d.is_dir() else Path.home()


# Links the frontend may ask the OS to open — only the platforms we publish to.
_OPENABLE_URL = re.compile(
    r"^https://(www\.|studio\.)?youtube\.com/|^https://youtu\.be/"
    # where to install the agent CLIs (Settings → "como instalar")
    r"|^https://(docs\.claude\.com|cursor\.com|antigravity\.google|opencode\.ai|ollama\.com"
    r"|developers\.openai\.com|openrouter\.ai)(/|$)"
    # the Google Cloud console (Configurações → YouTube, step by step)
    r"|^https://console\.cloud\.google\.com/"
    # Meta's developer dashboard and Instagram (Configurações → Instagram, step by step; a published Reel)
    r"|^https://(developers\.facebook\.com|www\.instagram\.com|help\.instagram\.com)/"
)


def open_url(url: str, *, run: Callable[..., object] = subprocess.Popen) -> bool:
    """Open a platform or agent-CLI link in the default browser (the webview won't)."""
    if not isinstance(url, str) or not _OPENABLE_URL.match(url):
        return False
    if sys.platform == "darwin":
        cmd = ["open", url]
    elif sys.platform == "win32":
        cmd = ["cmd", "/c", "start", "", url]
    else:
        cmd = ["xdg-open", url]
    run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return True


def result(video_id: str) -> dict | None:
    """Everything the "Resultado" screen shows: metadata + the files on disk."""
    ws = library_root() / video_id
    if not (ws / "pipeline.json").exists():
        return None
    p = pl.load(ws)

    files = {}
    for kind in ARTIFACT_SUFFIXES:
        path = artifact_path(video_id, kind)
        if path is not None:
            files[kind] = {"path": str(path), "size": path.stat().st_size}

    metadata = _read_json(ws / "metadata.json")
    if isinstance(metadata, dict) and metadata.get("chapters"):
        # The screen copies the description as it goes on YouTube: chapters included.
        metadata = {
            **metadata,
            "youtube_description": description_with_chapters(
                metadata.get("youtube_description") or "", metadata["chapters"]
            ),
        }
    return {
        "id": video_id,
        "name": p.get("name"),
        "video_name": p.get("video_name", video_id),
        "type": p.get("type"),
        "status": overall_status(p),
        "metadata": metadata if isinstance(metadata, dict) else None,
        "files": files,
        "thumbnails": thumbnail_options(video_id),
        "token_stats": p.get("token_stats"),
    }


# ── Thumbnail A/B/C: qual vai na publicação ───────────────────────────────────

# Variation id → the artifact kind it is served as (ARTIFACT_SUFFIXES).
THUMB_KINDS = {"A": "thumbnail", "B": "thumbnail_b", "C": "thumbnail_c"}


def _thumbnail_items(video_id: str, ws: Path) -> list[dict]:
    """The variations that exist in the output folder, in A/B/C order, with
    what metadata.json says about them (layout, QA). A workspace from before
    the variations has just A."""
    from auto_edit import thumb_variants as tv

    metadata = _read_json(ws / "metadata.json")
    recorded = {v["id"]: v for v in tv.generated(metadata)} if isinstance(metadata, dict) else {}
    items = []
    for variant, kind in THUMB_KINDS.items():
        if artifact_path(video_id, kind) is None:
            continue
        info = recorded.get(variant, {})
        items.append({
            "id": variant,
            "kind": kind,
            "layout": info.get("layout") or tv.LABELS[variant],
            "qa": info.get("qa"),
            "qa_reasons": info.get("qa_reasons") or [],
        })
    return items


def chosen_thumbnail(video_id: str) -> str | None:
    """The variation that goes with the upload: the saved choice while its
    file exists, else A (else the first one there is). None without any."""
    ws = library_root() / video_id
    if not (ws / "pipeline.json").exists():
        return None
    ids = [i["id"] for i in _thumbnail_items(video_id, ws)]
    if not ids:
        return None
    choice = pl.load(ws).get("thumbnail_choice")
    if choice in ids:
        return choice
    return "A" if "A" in ids else ids[0]


def thumbnail_options(video_id: str) -> list[dict]:
    """What the Resultado screen lists: each variation, and which one is chosen."""
    ws = library_root() / video_id
    if not (ws / "pipeline.json").exists():
        return []
    chosen = chosen_thumbnail(video_id)
    return [{**i, "chosen": i["id"] == chosen} for i in _thumbnail_items(video_id, ws)]


def set_thumbnail_choice(video_id: str, variant: str) -> list[dict]:
    """Save which variation the upload uses (pipeline.json `thumbnail_choice`).

    FileNotFoundError for an unknown workspace, ValueError for a variation
    that doesn't exist for this video.
    """
    ws = library_root() / video_id
    if not (ws / "pipeline.json").exists():
        raise FileNotFoundError(f"no workspace for: {video_id}")
    variant = str(variant or "").strip().upper()
    if variant not in {i["id"] for i in _thumbnail_items(video_id, ws)}:
        raise ValueError(f"thumbnail {variant or '?'} não existe pra este vídeo")
    p = pl.load(ws)
    p["thumbnail_choice"] = variant
    pl.save(ws, p)
    return thumbnail_options(video_id)


# ── Cut plan (read + edit) ────────────────────────────────────────────────────

PLAN_FILES = ("reviewed_plan.json", "cut_plan.json")
AGENT_PLAN_BACKUP = "reviewed_plan.agent.json"


def _plan_path(ws: Path) -> Path | None:
    """The plan the executor would use, falling back to the planner's draft."""
    for name in PLAN_FILES:
        if (ws / name).exists():
            return ws / name
    return None


def _transcript_text(segments: list[dict], start: float, end: float, limit: int = 400) -> str:
    """Whatever was said inside a window — that's what makes a cut reviewable."""
    said = [
        (s.get("text") or "").strip()
        for s in segments
        if s.get("end", 0) > start and s.get("start", 0) < end
    ]
    text = " ".join(t for t in said if t)
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def read_plan(video_id: str) -> dict | None:
    """The cut plan of a workspace, enriched with what is said in each segment.

    Returns None when the workspace doesn't exist or hasn't planned yet — the
    plan only shows up after the `plan`/`review` stages.
    """
    ws = library_root() / video_id
    if not (ws / "pipeline.json").exists():
        return None
    path = _plan_path(ws)
    if path is None:
        return None
    plan = _read_json(path)
    if not isinstance(plan, dict):
        return None

    transcription = _read_json(ws / "transcription.json")
    segments = []
    duration = None
    if isinstance(transcription, dict):
        segments = transcription.get("segments") or []
        duration = transcription.get("duration")

    kept = []
    for i, seg in enumerate(plan.get("kept_segments") or []):
        try:
            start, end = float(seg["start"]), float(seg["end"])
        except (KeyError, TypeError, ValueError):
            continue
        kept.append(
            {
                "index": i,
                "start": start,
                "end": end,
                "duration": round(end - start, 3),
                "summary": seg.get("summary") or seg.get("reason"),
                "text": _transcript_text(segments, start, end),
            }
        )

    cuts = []
    for cut in plan.get("cuts") or []:
        try:
            start, end = float(cut["start"]), float(cut["end"])
        except (KeyError, TypeError, ValueError):
            continue
        cuts.append(
            {
                "start": start,
                "end": end,
                "duration": round(end - start, 3),
                "reason": cut.get("reason"),
                "type": cut.get("type"),
            }
        )

    return {
        "id": video_id,
        "name": pl.load(ws).get("name"),
        "source": path.name,
        "editable": path.name == "reviewed_plan.json",
        "duration": duration,
        "kept_total": round(sum(k["duration"] for k in kept), 3),
        "kept_segments": kept,
        "cuts": cuts,
        "dropped_blocks": plan.get("dropped_blocks"),
    }


def write_plan(video_id: str, kept_segments: list[dict]) -> dict:
    """Replace the kept segments of a workspace's plan.

    Everything else in the plan (cuts, dropped_blocks, …) is preserved, and the
    agent's own version is kept once as `reviewed_plan.agent.json` so an edit
    made by hand never destroys what the planner proposed.
    """
    ws = library_root() / video_id
    if not (ws / "pipeline.json").exists():
        raise FileNotFoundError(f"no workspace for: {video_id}")
    if not isinstance(kept_segments, list) or not kept_segments:
        raise ValueError("kept_segments must be a non-empty list")

    cleaned: list[dict] = []
    for i, seg in enumerate(kept_segments):
        try:
            start, end = float(seg["start"]), float(seg["end"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"kept_segments[{i}] needs numeric start and end") from exc
        if start < 0:
            raise ValueError(f"kept_segments[{i}] start is negative")
        if end <= start:
            raise ValueError(f"kept_segments[{i}] end must be greater than start")
        entry = {"start": round(start, 3), "end": round(end, 3)}
        if seg.get("summary"):
            entry["summary"] = seg["summary"]
        cleaned.append(entry)
    cleaned.sort(key=lambda s: s["start"])

    path = _plan_path(ws)
    base = _read_json(path) if path else None
    plan = dict(base) if isinstance(base, dict) else {}

    target = ws / "reviewed_plan.json"
    backup = ws / AGENT_PLAN_BACKUP
    if target.exists() and not backup.exists():
        backup.write_text(target.read_text(encoding="utf-8"), encoding="utf-8")

    plan["kept_segments"] = cleaned
    target.write_text(json.dumps(plan, indent=2, ensure_ascii=False), encoding="utf-8")
    return read_plan(video_id) or {}


def _workspace(video_id: str) -> Path:
    ws = library_root() / video_id
    if not (ws / "pipeline.json").exists():
        raise FileNotFoundError(f"no workspace for: {video_id}")
    return ws


def resolve_video(ref: str) -> str | None:
    """Workspace id for what a person (or Claude) calls a video: the id itself,
    or the path of the original file. With several edits of the same file,
    the most recent one. None when nothing matches."""
    ref = str(ref or "").strip()
    if not ref:
        return None
    root = library_root()
    if "/" not in ref and "\\" not in ref and (root / ref / "pipeline.json").exists():
        return ref
    try:
        target = Path(os.path.expanduser(ref)).resolve()
    except (OSError, RuntimeError):
        return None
    matches = []
    for pj in root.glob("*/pipeline.json"):
        data = _read_json(pj)
        if not isinstance(data, dict) or not data.get("video_path"):
            continue
        try:
            same = Path(data["video_path"]).resolve() == target
        except (OSError, RuntimeError):
            same = False
        if same:
            matches.append((str(data.get("created_at") or ""), pj.parent.name))
    if matches:
        return max(matches)[1]
    stem = root / target.stem
    return target.stem if (stem / "pipeline.json").exists() else None


def _subtract(segments: list[dict], windows: list[tuple[float, float]], min_piece: float = 0.1) -> list[dict]:
    """Kept segments minus the windows; pieces keep their summary."""
    out = []
    for seg in segments:
        pieces = [(float(seg["start"]), float(seg["end"]))]
        for ws_, we in windows:
            nxt = []
            for s_, e_ in pieces:
                if we <= s_ or ws_ >= e_:
                    nxt.append((s_, e_))
                    continue
                if ws_ > s_:
                    nxt.append((s_, ws_))
                if we < e_:
                    nxt.append((we, e_))
            pieces = nxt
        for s_, e_ in pieces:
            if e_ - s_ >= min_piece:
                piece = {"start": s_, "end": e_}
                if seg.get("summary"):
                    piece["summary"] = seg["summary"]
                out.append(piece)
    return out


def cut_range(video_id: str, start: float, end: float, *, timeline: str = "edited") -> dict:
    """Remove a window from the cut plan ("tira de 2:10 a 2:25").

    `timeline="edited"` (default) is the time of the video the person
    watched — what the executor last rendered, or the planned cut; it may
    span a cut and become two windows of the original. `"original"` is the
    raw recording. Takes effect on the next render (resume from execute).
    """
    from auto_edit import effects as fx

    ws = _workspace(video_id)
    start, end = float(start), float(end)
    if end <= start:
        raise ValueError("end precisa ser maior que start")
    plan = read_plan(video_id)
    if not plan or not plan.get("kept_segments"):
        raise ValueError("este vídeo ainda não tem plano de cortes")
    if timeline == "edited":
        windows = fx.to_original(start, end, fx.playback(ws))
        if not windows:
            raise ValueError("esse trecho está fora do vídeo editado")
    elif timeline == "original":
        windows = [(start, end)]
    else:
        raise ValueError("timeline é edited ou original")
    kept = _subtract(plan["kept_segments"], windows)
    if not kept:
        raise ValueError("isso cortaria o vídeo inteiro")
    data = write_plan(video_id, kept)
    data["removed_windows"] = [{"start": s_, "end": e_} for s_, e_ in windows]
    return data


# ── Pedidos livres: efeitos (zoom / b-roll) ───────────────────────────────────


def _source_dir(ws: Path) -> Path | None:
    vp = pl.load(ws).get("video_path")
    return Path(vp).parent if vp else None


def read_effects(video_id: str) -> dict:
    """The effects of a workspace, each with where it plays in the edited
    video, plus notes about the ones that wouldn't render."""
    from auto_edit import effects as fx

    ws = _workspace(video_id)
    raw = fx.load(ws)
    valid, notes = fx.validate(raw, _source_dir(ws))
    play = fx.playback(ws)
    placed, more = fx.plan_effects(valid, play)
    return {
        "id": video_id,
        "effects": [{"index": i, **e} for i, e in enumerate(placed)],
        "stored": len(raw),
        "notes": notes + more,
        "edited_duration": round(fx.edited_duration(play), 3) if play else None,
        # Effects are burned at execute: after a change, resume from there.
        "rerender_from": "execute",
    }


def add_effect(video_id: str, effect: dict, *, timeline: str = "edited") -> dict:
    """Add a zoom / b-roll. Times in the edited video by default (what the
    person watched), stored in original time. ValueError with the reason
    when it can't render (bad type, missing file, lands on a cut, overlaps)."""
    from auto_edit import effects as fx

    ws = _workspace(video_id)
    if not isinstance(effect, dict):
        raise ValueError("efeito precisa ser um objeto")
    base = _source_dir(ws)
    try:
        start, end = float(effect["start"]), float(effect["end"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("efeito precisa de start e end numéricos") from exc
    play = fx.playback(ws)
    if timeline == "edited":
        if not play:
            raise ValueError("este vídeo ainda não tem corte: use timeline=original")
        pieces = fx.to_original(start, end, play)
        if not pieces:
            raise ValueError("esse trecho está fora do vídeo editado")
    elif timeline == "original":
        pieces = [(start, end)]
    else:
        raise ValueError("timeline é edited ou original")

    new = []
    offset = float(effect.get("offset") or 0)
    for s_, e_ in pieces:
        try:
            item = fx.clean({**effect, "start": s_, "end": e_, "offset": offset}, base)
        except fx.EffectError as exc:
            if len(pieces) > 1 and "curto demais" in str(exc):
                offset += e_ - s_
                continue  # a sliver on the far side of a cut
            raise ValueError(str(exc)) from exc
        new.append(item)
        offset += e_ - s_
    if not new:
        raise ValueError("efeito curto demais depois de recortado pelos cortes")

    existing = fx.load(ws)
    valid, _ = fx.validate(existing, base)
    for item in new:
        if any(fx._overlaps(item, other) for other in valid):
            raise ValueError(f"já tem um {item['type']} nesse trecho")
    if play:
        _, notes = fx.plan_effects(new, play)
        if notes and len(notes) == len(new):
            raise ValueError("esse trecho foi cortado do vídeo: o efeito não apareceria")
    if len(existing) + len(new) > fx.MAX_EFFECTS:
        raise ValueError(f"máximo de {fx.MAX_EFFECTS} efeitos")
    fx.save(ws, existing + new)
    return read_effects(video_id)


def remove_effect(video_id: str, index: int | None = None) -> dict:
    """Remove one effect (by the index read_effects shows) or, with None, all."""
    from auto_edit import effects as fx

    ws = _workspace(video_id)
    if index is None:
        fx.save(ws, [])
        return read_effects(video_id)
    shown = read_effects(video_id)["effects"]
    if not 0 <= int(index) < len(shown):
        raise ValueError(f"não existe efeito {index}")
    target = shown[int(index)]
    keep = [e for e in fx.load(ws)
            if not (e.get("type") == target["type"]
                    and abs(float(e.get("start", -1)) - target["start"]) < 1e-3
                    and abs(float(e.get("end", -1)) - target["end"]) < 1e-3)]
    fx.save(ws, keep)
    return read_effects(video_id)


# ── Shorts derivados (read model) ─────────────────────────────────────────────


def shorts_state(video_id: str, max_duration: float = sh.DEFAULT_MAX_DURATION) -> dict | None:
    """The shorts candidates of a finished long, as the "Shorts" screen shows them.

    Mirrors `auto-edit shorts <video>` without --pick: same validation, same
    score order, same numbering. The number a candidate gets here is the one
    `cut` takes and the `_shortN` suffix of its workspace. `eligible` is False
    (with the reason) for anything that isn't a finished long; `has_plan` is
    False until the clipper ran once.
    """
    ws = library_root() / video_id
    if not (ws / "pipeline.json").exists():
        return None

    state: dict = {
        "id": video_id,
        "name": pl.load(ws).get("name"),
        "eligible": False,
        "reason": None,
        "has_plan": False,
        "max_duration": max_duration,
        "clips": [],
        "rejected": [],
        "notes": "",
    }
    try:
        long_pipeline = sh.require_finished_long(ws)
        sh.long_source_video(ws)
    except sh.ShortsError as exc:
        state["reason"] = str(exc)
        return state
    state["eligible"] = True

    if not (ws / sh.CLIPS_PLAN_NAME).exists():
        return state
    try:
        clips, rejected = sh.load_clips_plan(ws, max_duration=max_duration)
    except (sh.ShortsError, ValueError) as exc:
        state["reason"] = f"{sh.CLIPS_PLAN_NAME} ilegível: {exc}"
        return state

    post_cut = _read_json(ws / sh.POST_CUT_NAME)
    segments = post_cut.get("segments") or [] if isinstance(post_cut, dict) else []
    overlaps = sh.overlapping_indices(clips)

    items = []
    for i, clip in enumerate(clips):
        number = i + 1
        start, end = float(clip["start"]), float(clip["end"])
        short_ws = sh.short_workspace_path(ws, long_pipeline, number)
        existing = None
        if (short_ws / "pipeline.json").exists():
            existing = {
                "id": short_ws.name,
                "status": overall_status(pl.load(short_ws)),
                "overwrite_warning": sh.overwrite_warning(ws, long_pipeline, clip, number),
            }
        items.append(
            {
                "number": number,
                "start": start,
                "end": end,
                "duration": round(end - start, 3),
                "score": clip.get("score"),
                "hook": clip.get("hook") or "",
                "reason": clip.get("reason") or clip.get("why"),
                "text": _transcript_text(segments, start, end),
                "overlaps": i in overlaps,
                "short": existing,
            }
        )

    state.update(
        has_plan=True, clips=items, rejected=rejected, notes=sh.plan_notes(ws)
    )
    return state


# ── Publicação (YouTube) ──────────────────────────────────────────────────────

# The OAuth consent runs in a background thread: it blocks until the user
# authorizes in the browser, and the frontend polls `youtube_account()`.
_yt_connect = {"status": "idle", "error": None}
_yt_lock = threading.Lock()


def youtube_account() -> dict:
    with _yt_lock:
        connecting = _yt_connect["status"] == "connecting"
        error = _yt_connect["error"]
    return {
        "connected": yt.is_connected(),
        "needs_reconnect": yt.needs_reconnect(),
        "channel": yt.channel_title(),
        "connecting": connecting,
        "error": error,
        "has_client_secret": yt.client_config() is not None,
        "client_id": yt.client_id(),
    }


YT_CLIENT_MAX = 64 * 1024  # the JSON Google hands out is well under 1 KB


def set_youtube_client(*, path: str | None = None, content: str | None = None) -> dict:
    """Keep the Google OAuth client from the JSON picked in Configurações →
    YouTube (`path`) or read by the browser (`content`). The account state, or
    `yt.AuthError` saying what's wrong with the file."""
    if content is None:
        p = Path(path or "").expanduser()
        if p.suffix.lower() != ".json" or not p.is_file():
            raise yt.AuthError("Escolha o arquivo .json que o Google Cloud baixou.")
        if p.stat().st_size > YT_CLIENT_MAX:
            raise yt.AuthError("Esse arquivo é grande demais pra ser um cliente OAuth do Google.")
        content = p.read_text(encoding="utf-8")
    yt.save_client(content)
    with _yt_lock:
        _yt_connect["error"] = None  # an old failure no longer applies
    return youtube_account()


def connect_youtube(*, connect: Callable[[], object] = yt.connect) -> dict:
    """Start the OAuth consent (opens the browser). Returns the account state."""
    with _yt_lock:
        already = _yt_connect["status"] == "connecting"
        if not already:
            _yt_connect.update(status="connecting", error=None, cancelled=False)
    if already:  # outside the lock: youtube_account() takes it too
        return youtube_account()

    def _run() -> None:
        error = None
        try:
            connect()
        except Exception as exc:  # surfaced to the UI as-is
            error = str(exc)
        with _yt_lock:
            # cancelled from the app (this attempt): the way it ended isn't an error
            _yt_connect.update(status="idle", error=None if _yt_connect.get("cancelled") else error)

    threading.Thread(target=_run, name="youtube-connect", daemon=True).start()
    return youtube_account()


def cancel_youtube_connect(*, wait: float = 5.0) -> dict:
    """Stop waiting for the browser (the tab was closed, or it was the wrong
    account). Waits a moment for the consent to wind down, then the state."""
    with _yt_lock:
        waiting = _yt_connect["status"] == "connecting"
        if waiting:
            _yt_connect["cancelled"] = True
    if waiting and yt.cancel_consent():
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            with _yt_lock:
                if _yt_connect["status"] != "connecting":
                    break
            time.sleep(0.1)
    return youtube_account()


def disconnect_youtube() -> dict:
    yt.disconnect()
    return youtube_account()


def publish_live(video_id: str, *, fetch: Callable[[list[str]], dict] | None = None) -> dict | None:
    """The sent videos as YouTube has them now (the Publicar card asks after
    showing what publish.json says). `checked` False: couldn't ask (not
    connected, offline); True and an id missing: it was deleted."""
    ws = library_root() / video_id
    if not (ws / "pipeline.json").exists():
        return None
    ids = [r["video_id"] for r in yt.read_record(ws).get("youtube", []) if r.get("video_id")]
    if not ids or not yt.is_connected():
        return {"checked": False, "videos": {}}
    try:
        videos = (fetch or yt.live_status)(ids)
    except Exception as exc:  # network, expired token: the card keeps the record
        return {"checked": False, "videos": {}, "error": str(exc)}
    yt.mark_gone(ws, set(ids), set(videos))  # deleted on YouTube: Edições stops saying "Publicado"
    return {"checked": True, "videos": videos}


PUBLISHED_CHECK_EVERY = 60.0  # seconds between Edições' checks on YouTube
_published_checked_at: float | None = None


def refresh_published(
    *, fetch: Callable[[list[str]], dict] | None = None, now: Callable[[], float] = time.monotonic,
) -> dict:
    """Ask YouTube, in one go, which sent videos are still there (Edições,
    when it opens) and mark the deleted ones in each publish.json. At most
    once a minute. {"checked", "changed"}: changed → the list is stale."""
    global _published_checked_at
    if _published_checked_at is not None and now() - _published_checked_at < PUBLISHED_CHECK_EVERY:
        return {"checked": False, "changed": False}
    root = library_root()
    sent: dict[Path, set[str]] = {}
    for record in root.glob(f"*/{yt.RECORD_NAME}") if root.is_dir() else []:
        ids = {r["video_id"] for r in yt.read_record(record.parent).get("youtube", []) if r.get("video_id")}
        if ids:
            sent[record.parent] = ids
    if not sent or not yt.is_connected():
        return {"checked": False, "changed": False}
    try:
        found = set((fetch or yt.live_status)(sorted(set().union(*sent.values()))))
    except Exception as exc:  # network, expired token: the list keeps what was recorded
        return {"checked": False, "changed": False, "error": str(exc)}
    _published_checked_at = now()
    changed = [yt.mark_gone(ws, ids, found & ids) for ws, ids in sent.items()]
    return {"checked": True, "changed": any(changed)}


def publish_state(video_id: str) -> dict | None:
    """What the "Publicar" card shows: defaults from metadata + past publishes."""
    ws = library_root() / video_id
    if not (ws / "pipeline.json").exists():
        return None
    p = pl.load(ws)
    video = artifact_path(video_id, "video")
    reason = None
    if p.get("current_stage") != "done":
        reason = "o vídeo ainda não terminou de editar"
    elif video is None:
        reason = "o vídeo final não está em output/"
    metadata = _read_json(ws / "metadata.json")
    is_short = p.get("type") == "short"
    return {
        "id": video_id,
        "type": p.get("type"),
        "eligible": reason is None,
        "reason": reason,
        "defaults": {
            **yt.defaults(p, metadata if isinstance(metadata, dict) else None),
            "privacy": "private",
        },
        # A API não aceita thumbnail personalizada em Shorts.
        "thumbnail": not is_short and chosen_thumbnail(video_id) is not None,
        # Which variation (A/B/C) goes with the upload — the API takes only one.
        "thumbnail_variant": None if is_short else chosen_thumbnail(video_id),
        # Legenda como faixa só no long (o short já tem legenda queimada).
        "captions": not is_short and artifact_path(video_id, "captions") is not None,
        "pinned_comment": (metadata or {}).get("pinned_comment") if isinstance(metadata, dict) else None,
        "title_options": [] if is_short else pl.title_options(metadata),
        "next_video": None if is_short else pl.next_video(metadata),
        "limits": {"title": yt.TITLE_MAX, "description": yt.DESCRIPTION_MAX},
        "published": yt.read_record(ws).get("youtube", []),
        "account": youtube_account(),
        "instagram": _instagram_state(ws, p, metadata if isinstance(metadata, dict) else None, video),
    }


def _video_seconds(path: Path) -> float | None:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=30,
        ).stdout.strip()
        return float(out)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _instagram_state(ws: Path, p: dict, metadata: dict | None, video: Path | None) -> dict:
    """The Instagram part of the Publicar card: caption, what blocks it, history."""
    problem = None
    if video is not None:
        problem = ig.check_video(video, _video_seconds(video))
    return {
        "defaults": {"caption": ig.default_caption(p, metadata), "trial": "off", "share_to_feed": True},
        "problem": problem,
        "limits": {"caption": ig.CAPTION_MAX, "hashtags": ig.HASHTAGS_MAX},
        "published": yt.read_record(ws).get("instagram", []),
        "account": instagram_account(),
    }


def instagram_account() -> dict:
    return ig.account()


def connect_instagram(token: str) -> dict:
    return ig.connect_instagram(token)


def connect_instagram_facebook(app_id: str, app_secret: str, user_token: str, page_id: str | None = None) -> dict:
    return ig.connect_facebook(app_id, app_secret, user_token, page_id)


def disconnect_instagram() -> dict:
    ig.disconnect()
    return ig.account()


def prepare_publish_instagram(video_id: str, fields: dict, *, force: bool = False) -> dict:
    """The kwargs of run_publish_instagram (but `emit`), after the checks."""
    ws = library_root() / video_id
    if not (ws / "pipeline.json").exists():
        raise FileNotFoundError(f"no workspace for: {video_id}")
    state = publish_state(video_id)
    if not state["eligible"]:
        raise ig.PublishError(state["reason"])
    insta = state["instagram"]
    if insta["problem"]:
        raise ig.PublishError(insta["problem"])
    if not insta["account"]["connected"]:
        raise ig.PublishError("Instagram não conectado. Conecte em Configurações → Instagram.")
    if ig.on_instagram(insta["published"]) and not force:
        raise ig.PublishError("este vídeo já foi publicado no Instagram")
    trial = fields.get("trial") or "off"
    if trial not in ig.TRIAL:
        raise ig.PublishError(f"Reel de teste inválido: {trial!r} (off, manual ou auto)")
    caption = ig.check_caption(fields.get("caption", insta["defaults"]["caption"]))
    cover = None
    if fields.get("cover", True):
        # The long's chosen thumbnail as the Reel cover; a short keeps the frame Meta picks.
        kind = THUMB_KINDS.get(chosen_thumbnail(video_id) or "") if state["type"] != "short" else None
        cover = artifact_path(video_id, kind) if kind else None
    return {
        "ws": ws, "video": artifact_path(video_id, "video"), "caption": caption, "trial": trial,
        "share_to_feed": bool(fields.get("share_to_feed", True)), "cover": cover,
        "transport": fields.get("transport") or None,
    }


def run_publish_instagram(
    ws: Path, *, video: Path, caption: str, trial: str, share_to_feed: bool,
    cover: Path | None, transport: str | None, emit: Emit,
    publish: Callable[..., dict] | None = None,
) -> dict:
    """Send the Reel with progress events, then record it in the workspace."""
    publish = publish or ig.publish
    last = {"pct": -1}

    def progress(frac: float) -> None:
        pct = int(frac * 100)
        if pct != last["pct"]:
            last["pct"] = pct
            emit({"type": "progress", "pct": pct})

    def log(line: str) -> None:
        emit({"type": "log", "line": line})

    ready = ig.ready_video(video, ws)
    if cover is not None:
        cover = ig.cover_jpeg(cover, ws)
    if trial != "off":
        log("Reel de teste: aparece só pra quem não te segue" + (
            "; promova pro perfil no app do Instagram" if trial == "manual" else
            "; o Instagram promove pro perfil se for bem"))
    res = publish(ready, caption=caption, trial=trial, share_to_feed=share_to_feed, cover=cover,
                  transport=transport, log=log, on_progress=progress)
    entry = {**res, "caption": caption, "share_to_feed": share_to_feed if trial == "off" else False}
    yt.add_record(ws, "instagram", entry)
    emit({"type": "done", "status": "done", "url": res.get("permalink"), "media_id": res["media_id"]})
    return entry


def publish_instagram_now(video_id: str, fields: dict, *, force: bool = False) -> dict:
    """Publish and wait (CLI / MCP): the publish.json entry plus the log."""
    job = prepare_publish_instagram(video_id, fields, force=force)
    log: list[str] = []

    def emit(ev: Event) -> None:
        if ev.get("type") == "log":
            log.append(ev["line"])

    entry = run_publish_instagram(emit=emit, **job)
    return {**entry, "log": log}


def run_publish_youtube(
    ws: Path,
    body: dict,
    *,
    video: Path,
    thumbnail: Path | None,
    emit: Emit,
    captions: Path | None = None,
    language: str | None = None,
    comment: str | None = None,
    upload: Callable[..., dict] = yt.upload,
) -> dict:
    """Upload with progress events, then record it in the workspace."""
    size_mb = video.stat().st_size / (1024 * 1024)
    emit({"type": "log", "line": f"enviando {video.name} ({size_mb:.0f} MB) pro YouTube…"})
    last = {"pct": -1}

    def progress(frac: float) -> None:
        pct = int(frac * 100)
        if pct != last["pct"]:
            last["pct"] = pct
            emit({"type": "progress", "pct": pct})

    if thumbnail is not None:
        thumbnail = yt.prepare_thumbnail(thumbnail, ws)
    res = upload(
        video, body, thumbnail=thumbnail, captions=captions, language=language,
        comment=comment, on_progress=progress,
    )
    for warning in res.get("warnings", []):
        emit({"type": "log", "line": f"aviso: {warning}"})
    entry = {
        "video_id": res["video_id"],
        "url": res["url"],
        "title": body["snippet"]["title"],
        "privacy": body["status"]["privacyStatus"],
        "publish_at": body["status"].get("publishAt"),
        "warnings": res.get("warnings", []),
        "captions": bool(res.get("captions")),
        "comment_id": res.get("comment_id"),
    }
    yt.add_record(ws, "youtube", entry)
    emit({"type": "done", "status": "done", "url": res["url"], "video_id": res["video_id"]})
    return entry


# ── Retenção (YouTube Analytics) ──────────────────────────────────────────────


def retention_state(video_id: str) -> dict | None:
    """The saved retention analysis of a published video (no API call)."""
    ws = library_root() / video_id
    if not (ws / "pipeline.json").exists():
        return None
    return {
        "id": video_id,
        "youtube_id": ret.youtube_id(ws),
        "data": ret.load(ws),
        # This video vs the ones of its type published before it.
        "versus_previous": ret.versus_previous(library_root(), ws),
        "account": youtube_account(),
    }


def retention_trend(video_type: str | None = None) -> dict:
    """The channel's retention over time and with/without the planner's lessons."""
    if video_type not in (None, "long", "short"):
        raise ValueError("type é long ou short")
    return ret.trend(library_root(), video_type)


def refresh_retention(video_id: str, *, fetch: Callable[[str], list] | None = None) -> dict:
    """Fetch the curve from YouTube now and save the analysis.

    Raises FileNotFoundError (no workspace), RetentionError (not published /
    no curve yet) or AuthError (not connected) — the API shows them as is.
    """
    ws = library_root() / video_id
    if not (ws / "pipeline.json").exists():
        raise FileNotFoundError(f"no workspace for: {video_id}")
    if fetch is None:
        from auto_edit import youtube_auth
        from auto_edit.insights.youtube import YouTubeConnector

        youtube_auth.credentials()  # AuthError when not connected: no browser from here
        fetch = YouTubeConnector().fetch_retention
    ret.refresh(ws, fetch)
    return retention_state(video_id)


# ── Live job registry ─────────────────────────────────────────────────────────

# An event is a plain dict: {"type": "log"|"stage"|"done"|"error", ...}.
Event = dict
Emit = Callable[[Event], None]
_SENTINEL: Event = {"type": "_end"}


@dataclass
class Job:
    id: str
    video_id: str
    kind: str  # "edit" | "resume"
    status: str = "running"  # running | done | failed | cancelled
    history: list[Event] = field(default_factory=list)
    cancelled: bool = False
    procs: list = field(default_factory=list)  # processes this job started (to stop them)
    _subscribers: set[Queue] = field(default_factory=set)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    started_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def emit(self, event: Event) -> None:
        with self._lock:
            self.history.append(event)
            if event.get("status") == "cancelled" or (self.cancelled and event.get("type") == "error"):
                self.status = "cancelled"
            elif event.get("type") == "done":
                self.status = "done"
            elif event.get("type") == "error":
                self.status = "failed"
            subs = list(self._subscribers)
        for q in subs:
            q.put(event)

    def close(self) -> None:
        with self._lock:
            subs = list(self._subscribers)
        for q in subs:
            q.put(_SENTINEL)

    def subscribe(self) -> Iterator[Event]:
        """Yield backlog then live events until the job ends. Drop the sub on exit."""
        q: Queue = Queue()
        with self._lock:
            backlog = list(self.history)
            finished = self.status != "running"
            self._subscribers.add(q)
        try:
            for ev in backlog:
                yield ev
            if finished:
                return
            while True:
                ev = q.get()
                if ev is _SENTINEL:
                    return
                yield ev
        finally:
            with self._lock:
                self._subscribers.discard(q)


_current = threading.local()


def _register(proc) -> None:
    """Remember a process the current job started, so `stop` can end it."""
    job = getattr(_current, "job", None)
    if job is not None:
        job.procs.append(proc)


def _was_cancelled() -> bool:
    job = getattr(_current, "job", None)
    return bool(job and job.cancelled)


def _own_process_group() -> dict:
    """Popen kwargs that put ralph and everything it starts (python, ffmpeg,
    the agent CLI) in one group, so stopping kills all of them."""
    if sys.platform == "win32":
        return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
    return {"start_new_session": True}


def _kill_tree(pid: int) -> None:
    import signal

    try:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True)
        else:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def _ralph_pids(ws: Path) -> list[int]:
    """ralph.sh processes running on this workspace that the engine did not
    start (a CLI run, or one orphaned by an engine restart). POSIX only."""
    if sys.platform == "win32":
        return []
    target = str(ws.resolve())
    try:
        out = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True).stdout
    except OSError:
        return []
    pids = []
    for line in out.splitlines():
        pid, _, cmd = line.strip().partition(" ")
        if "ralph.sh" in cmd and target in cmd and pid.isdigit():
            pids.append(int(pid))
    return pids


def live_ralph_workspaces() -> set[str] | None:
    """Names of workspaces with a ralph.sh alive, or None when it can't be
    known (Windows) — then nothing is called interrupted."""
    if sys.platform == "win32":
        return None
    try:
        out = subprocess.run(["ps", "-axo", "command="], capture_output=True, text=True).stdout
    except OSError:
        return None
    names = set()
    for cmd in out.splitlines():
        if "ralph.sh" in cmd:
            names.add(Path(cmd.strip().split()[-1]).name)
    return names


class JobManager:
    """Tracks running pipeline jobs and their event streams (in-memory)."""

    def __init__(self) -> None:
        self._jobs: dict[str, Job] = {}
        self._by_video: dict[str, str] = {}
        self._queued: set[str] = set()
        self._lock = threading.Lock()

    def active_ids(self) -> set[str]:
        return self._ids_with_status("running")

    def queued_ids(self) -> set[str]:
        """Workspaces seeded and waiting for their turn (shorts cut in a row)."""
        with self._lock:
            return set(self._queued)

    def _busy(self, video_id: str) -> bool:
        if video_id in self.queued_ids():
            return True
        job = self.job_for_video(video_id)
        return job is not None and job.status == "running"

    def failed_ids(self) -> set[str]:
        """Videos whose latest job died — the library shows them as failed even
        when ralph never got far enough to mark a stage."""
        return self._ids_with_status("failed")

    def _ids_with_status(self, status: str) -> set[str]:
        with self._lock:
            return {
                self._jobs[jid].video_id
                for jid in self._by_video.values()
                if self._jobs[jid].status == status
            }

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            return self._jobs.get(job_id)

    def job_for_video(self, video_id: str) -> Job | None:
        with self._lock:
            jid = self._by_video.get(video_id)
            return self._jobs.get(jid) if jid else None

    def _spawn(self, video_id: str, kind: str, target: Callable[[Emit], int]) -> Job:
        job = Job(id=uuid.uuid4().hex[:12], video_id=video_id, kind=kind)
        with self._lock:
            self._jobs[job.id] = job
            self._by_video[video_id] = job.id

        def _run() -> None:
            _current.job = job
            try:
                target(job.emit)
            except Exception as exc:  # surface, never crash the thread silently
                job.emit({"type": "error", "message": f"{type(exc).__name__}: {exc}"})
            finally:
                if job.status == "running":
                    job.emit({"type": "done", "status": "done"})
                job.close()

        threading.Thread(target=_run, name=f"job-{job.id}", daemon=True).start()
        return job

    def run_task(self, kind: str, target: Callable[[Emit], None]) -> Job:
        """A job that isn't about a video (e.g. the AI creating a style): its
        events over /api/jobs/<id>/events, never listed as a video's job."""
        job = Job(id=uuid.uuid4().hex[:12], video_id=f"_{kind}", kind=kind)
        with self._lock:
            self._jobs[job.id] = job

        def _run() -> None:
            try:
                target(job.emit)
            except Exception as exc:  # surface, never crash the thread silently
                job.emit({"type": "error", "message": f"{type(exc).__name__}: {exc}"})
            finally:
                if job.status == "running":
                    job.emit({"type": "done", "status": "done"})
                job.close()

        threading.Thread(target=_run, name=f"task-{job.id}", daemon=True).start()
        return job

    def stop(self, video_id: str) -> dict:
        """Stop what is running on a workspace: the engine's job (ralph and
        everything it started), a ralph.sh started elsewhere, or a place in
        the shorts queue. Stages left "running" go back to "pending", so the
        video reads as stopped and can be resumed. Returns what was stopped.
        """
        ws = library_root() / video_id
        if not (ws / "pipeline.json").exists():
            raise FileNotFoundError(f"no workspace for: {video_id}")

        stopped: list[str] = []
        with self._lock:
            if video_id in self._queued:
                self._queued.discard(video_id)
                stopped.append("fila")
        job = self.job_for_video(video_id)
        if job is not None and job.status == "running":
            job.cancelled = True
            for proc in list(job.procs):
                _kill_tree(proc.pid)
            stopped.append("job")
        for pid in _ralph_pids(ws):
            _kill_tree(pid)
            stopped.append(f"ralph {pid}")

        p = pl.load(ws)
        reset = [name for name, info in p.get("stages", {}).items() if info.get("status") == "running"]
        for name in reset:
            p["stages"][name]["status"] = "pending"
        if reset:
            pl.save(ws, p)
        return {"id": video_id, "stopped": stopped, "reset_stages": reset}

    def start_edit(
        self,
        video_path: str,
        video_type: str,
        *,
        context: str = "",
        whisper_model: str = "small",
        language: str = "pt",
        max_iterations: int = 3,
        dry_run: bool = False,
        overlays_dir: str | None = None,
        caption_style: dict | None = None,
        cold_open: bool = False,
        reorder: bool = False,
        name: str | None = None,
    ) -> Job:
        video = Path(shell.native_path(Path(video_path).resolve()))
        if not video.exists():
            raise FileNotFoundError(f"file not found: {video}")
        ws = init_workspace(
            video_path=video,
            video_type=video_type,
            context=context,
            whisper_model=whisper_model,
            max_iterations=max_iterations,
            caption_style=caption_style or {},
            language=language,
        )
        if name:
            pl.set_name(ws, name)
        if cold_open:
            pl.set_cold_open(ws)
        if reorder:
            pl.set_reorder(ws)
        return self._spawn(
            ws.name,
            "edit",
            lambda emit: run_workspace(
                ws, dry_run=dry_run, language=language,
                overlays_dir=overlays_dir, emit=emit,
            ),
        )

    def resume_edit(
        self, video_id: str, from_stage: str, *, overlays_dir: str | None = None,
        caption_only: bool = False,
    ) -> Job:
        ws = library_root() / video_id
        if not (ws / "pipeline.json").exists():
            raise FileNotFoundError(f"no workspace for: {video_id}")
        p = pl.load(ws)
        if from_stage not in pl.STAGES:
            raise ValueError(f"unknown stage: {from_stage}")
        if caption_only and from_stage == "caption" and p.get("type") == "short":
            # Only re-burn the captions (metadata/thumbnail stay). A plain
            # resume from caption (failed/interrupted) runs everything after it.
            # Check before touching pipeline.json: a busy video stays as it is.
            if self._busy(video_id):
                raise ValueError(f"{video_id} já tem um job rodando")
            pl.recaption(ws)
        else:
            pl.set_stage(ws, from_stage)
        return self._spawn(
            video_id,
            "resume",
            lambda emit: run_workspace(
                ws, dry_run=False, language=p.get("language", "pt"),
                overlays_dir=overlays_dir, emit=emit,
            ),
        )


    def find_shorts(
        self, video_id: str, *, max_duration: float = sh.DEFAULT_MAX_DURATION
    ) -> Job:
        """Run the clipper over a finished long (`auto-edit shorts <video> --replan`).

        Raises FileNotFoundError for an unknown workspace and ShortsError when
        it isn't a finished long or something is already running on it.
        """
        ws = library_root() / video_id
        if not (ws / "pipeline.json").exists():
            raise FileNotFoundError(f"no workspace for: {video_id}")
        long_pipeline = sh.require_finished_long(ws)
        sh.long_source_video(ws)
        if self._busy(video_id):
            raise sh.ShortsError(f"{video_id} já tem um job rodando")
        return self._spawn(
            video_id,
            "shorts",
            lambda emit: run_clipper(
                ws, emit=emit, max_duration=max_duration,
                language=long_pipeline.get("language", "pt"),
            ),
        )

    def cut_shorts(
        self,
        video_id: str,
        picks: list[int],
        *,
        max_duration: float = sh.DEFAULT_MAX_DURATION,
    ) -> list[str]:
        """Seed one `_shortN` workspace per picked candidate and cut them in a row.

        `picks` are the 1-based numbers `shorts_state` shows. Every workspace is
        seeded up front, so all of them show up in the library right away (as
        "queued"); they then run one at a time, like the CLI's `--pick`, since
        each one is an FFmpeg encode plus agent calls. A failed short stops the
        queue — the rest stay seeded and can be resumed from `execute`.
        """
        ws = library_root() / video_id
        if not (ws / "pipeline.json").exists():
            raise FileNotFoundError(f"no workspace for: {video_id}")
        long_pipeline = sh.require_finished_long(ws)
        clips, _rejected = sh.load_clips_plan(ws, max_duration=max_duration)
        if not clips:
            raise sh.ShortsError("nenhum candidato a short pra cortar")
        try:
            numbers = sorted({int(n) for n in picks})
        except (TypeError, ValueError):
            raise sh.ShortsError("pick precisa ser uma lista de números") from None
        if not numbers:
            raise sh.ShortsError("escolha pelo menos um candidato")
        bad = [n for n in numbers if n < 1 or n > len(clips)]
        if bad:
            raise sh.ShortsError(f"fora da faixa: {bad}. Válidos: 1-{len(clips)}")

        targets = [sh.short_workspace_path(ws, long_pipeline, n) for n in numbers]
        busy = [t.name for t in targets if self._busy(t.name)]
        if busy:
            raise sh.ShortsError(f"já rodando: {', '.join(busy)}")

        seeded = [
            sh.seed_short_workspace(ws, long_pipeline, clips[n - 1], n) for n in numbers
        ]
        language = long_pipeline.get("language", "pt")
        with self._lock:
            self._queued.update(w.name for w in seeded)

        def _run_queue() -> None:
            stopped = False
            for short_ws in seeded:
                with self._lock:
                    was_queued = short_ws.name in self._queued
                    self._queued.discard(short_ws.name)
                if stopped or not was_queued:  # failed earlier, or stopped while waiting
                    continue
                job = self._spawn(
                    short_ws.name,
                    "short",
                    lambda emit, w=short_ws: run_workspace(w, language=language, emit=emit),
                )
                for _ev in job.subscribe():  # block until this short is done
                    pass
                stopped = job.status == "failed"

        threading.Thread(target=_run_queue, name=f"shorts-{video_id}", daemon=True).start()
        return [w.name for w in seeded]


    def publish_youtube(self, video_id: str, fields: dict, *, force: bool = False) -> Job:
        """Upload a finished video to YouTube as a job (progress over SSE).

        Raises FileNotFoundError for an unknown workspace and PublishError for
        anything the user has to fix (not done, not connected, bad fields,
        already published without `force`, busy).
        """
        if (library_root() / video_id / "pipeline.json").exists() and self._busy(video_id):
            raise yt.PublishError(f"{video_id} já tem um job rodando")
        job = prepare_publish(video_id, fields, force=force)
        return self._spawn(video_id, "publish", lambda emit: run_publish_youtube(emit=emit, **job))

    def publish_instagram(self, video_id: str, fields: dict, *, force: bool = False) -> Job:
        """Publish a finished video as an Instagram Reel (job, progress over SSE)."""
        if (library_root() / video_id / "pipeline.json").exists() and self._busy(video_id):
            raise ig.PublishError(f"{video_id} já tem um job rodando")
        job = prepare_publish_instagram(video_id, fields, force=force)
        return self._spawn(video_id, "publish-instagram", lambda emit: run_publish_instagram(emit=emit, **job))


def prepare_publish(video_id: str, fields: dict, *, force: bool = False) -> dict:
    """Everything an upload needs (the kwargs of run_publish_youtube but `emit`),
    after the checks: FileNotFoundError / PublishError like publish_youtube."""
    ws = library_root() / video_id
    if not (ws / "pipeline.json").exists():
        raise FileNotFoundError(f"no workspace for: {video_id}")
    state = publish_state(video_id)
    if not state["eligible"]:
        raise yt.PublishError(state["reason"])
    if not yt.is_connected():
        raise yt.PublishError("YouTube não conectado. Conecte a conta antes de publicar.")
    if yt.on_youtube(state["published"]) and not force:
        raise yt.PublishError("este vídeo já foi enviado pro YouTube")

    p = pl.load(ws)
    body = yt.build_body(
        title=fields.get("title", ""),
        description=fields.get("description", ""),
        tags=fields.get("tags") or [],
        privacy=fields.get("privacy") or "private",
        publish_at=fields.get("publish_at") or None,
        language=p.get("language"),
    )
    video = artifact_path(video_id, "video")
    thumbnail = None
    if state["thumbnail"]:
        thumbnail = artifact_path(video_id, THUMB_KINDS[state["thumbnail_variant"]])
    # Long only: the short already has its captions burned in.
    captions = None
    if state["captions"] and fields.get("captions", True):
        captions = artifact_path(video_id, "captions")
    comment = (fields.get("comment") or "").strip() or None
    return {
        "ws": ws, "body": body, "video": video, "thumbnail": thumbnail,
        "captions": captions, "language": p.get("language"), "comment": comment,
    }


def publish_now(video_id: str, fields: dict, *, force: bool = False) -> dict:
    """Upload and wait (MCP / scripts): the publish.json entry plus the log."""
    job = prepare_publish(video_id, fields, force=force)
    log: list[str] = []

    def emit(ev: Event) -> None:
        if ev.get("type") == "log":
            log.append(ev["line"])

    entry = run_publish_youtube(emit=emit, **job)
    return {**entry, "log": log}


# ── Pipeline runner (streams ralph.sh) ────────────────────────────────────────


def _ralph_env(ralph: Path, language: str) -> dict:
    from auto_edit import settings

    env = settings.env_from_settings()  # os.environ, gaps filled from settings.json
    env["AUTO_EDIT_REPO_ROOT"] = str(ralph.parent.resolve())
    env["AUTO_EDIT_LANGUAGE"] = language
    env.setdefault("AUTO_EDIT_LLM", "claude")
    env["PYTHON"] = os.environ.get("PYTHON", sys.executable)
    return shell.native_env(env)


def run_clipper(
    ws: Path,
    *,
    emit: Emit,
    max_duration: float = sh.DEFAULT_MAX_DURATION,
    language: str = "pt",
    popen: Callable[..., subprocess.Popen] = subprocess.Popen,
) -> int:
    """Run the clipper agent over a finished long, writing its clips_plan.json.

    Same invocation as `auto-edit shorts --replan`. Emits log lines, then
    done/error. `popen` is injectable for tests.
    """
    ralph = ralph_path()
    if not ralph.exists():
        emit({"type": "error", "message": f"ralph.sh not found at {ralph}"})
        return 1

    env = _ralph_env(ralph, language)
    env["AUTO_EDIT_CLIP_MAX_DUR"] = f"{max_duration:g}"
    agent_output = ws / ".output_clip.txt"
    agent_output.unlink(missing_ok=True)  # o motivo mostrado tem que ser desta execução
    proc = popen(
        [
            shell.bash(env), shell.native_path(ralph), "--agent", shell.native_path(ws.resolve()),
            "clip", str((ws / sh.CLIPS_PLAN_NAME).resolve()),
            str(ralph.parent / "agents" / "clipper.md"),
        ],
        cwd=shell.native_path(ralph.parent),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        **_own_process_group(),
    )
    _register(proc)
    if proc.stdout is not None:
        for raw in proc.stdout:
            line = raw.rstrip("\n")
            if line:
                emit({"type": "log", "line": line})

    rc = proc.wait()
    if _was_cancelled():
        emit({"type": "error", "status": "cancelled", "message": "parado"})
        return rc
    if rc == 0:
        emit({"type": "done", "status": "done"})
    else:
        emit({"type": "error", "status": "failed", "message": _clipper_failure(agent_output)})
    return rc


def _clipper_failure(agent_output: Path) -> str:
    """Why the clipper failed, in words the person can act on."""
    try:
        text = agent_output.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return "o clipper falhou"
    return text if agents.MODEL_LIMIT_MARK in text else "o clipper falhou"


def run_workspace(
    ws: Path,
    *,
    emit: Emit,
    dry_run: bool = False,
    language: str = "pt",
    overlays_dir: str | None = None,
    popen: Callable[..., subprocess.Popen] = subprocess.Popen,
) -> int:
    """Run ralph.sh on `ws`, emitting log/stage/done/error events. Returns rc.

    Stage transitions come from re-reading pipeline.json (the single source of
    truth ralph updates), so they stay accurate regardless of log formatting.
    `popen` is injectable for tests.
    """
    ralph = ralph_path()
    if not ralph.exists():
        emit({"type": "error", "message": f"ralph.sh not found at {ralph}"})
        return 1

    env = _ralph_env(ralph, language)
    if dry_run:
        env["AUTO_EDIT_DRY_RUN"] = "1"
    if overlays_dir:
        env["AUTO_EDIT_ASSETS_OVERLAYS"] = str(Path(overlays_dir).expanduser().resolve())

    proc = popen(
        [shell.bash(env), shell.native_path(ralph), shell.native_path(ws.resolve())],
        cwd=shell.native_path(ralph.parent),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        **_own_process_group(),
    )
    _register(proc)

    last_stage: str | None = None
    said_anything = False
    if proc.stdout is not None:
        for raw in proc.stdout:
            line = raw.rstrip("\n")
            if line:
                said_anything = True
                emit({"type": "log", "line": line})
            cur = _current_stage(ws)
            if cur and cur != last_stage:
                last_stage = cur
                emit({"type": "stage", "stage": cur})

    rc = proc.wait()
    if _was_cancelled():
        emit({"type": "error", "status": "cancelled", "message": "parado", "stage": _current_stage(ws)})
        return rc
    if rc == 0 and not said_anything:
        # ralph always logs "Starting pipeline"; silence means bash never ran
        # it (on Windows: the WSL launcher instead of the bundled Git bash).
        msg = f"o bash não rodou o pipeline ({shell.bash(env)}): {shell.probe_bash(env)}"
        emit({"type": "log", "line": msg})
        emit({"type": "error", "status": "failed", "message": msg, "stage": _current_stage(ws)})
        return 1
    if rc == 0:
        out = None
        try:
            out = _output_file(ws, pl.load(ws))
        except (FileNotFoundError, ValueError):
            pass
        emit({"type": "done", "status": "done", "output": str(out) if out else None})
    else:
        emit({"type": "error", "status": "failed", "stage": _current_stage(ws)})
    return rc


def _current_stage(ws: Path) -> str | None:
    try:
        return pl.load(ws).get("current_stage")
    except (FileNotFoundError, ValueError):
        return None


# Module-level manager the API layer shares.
jobs = JobManager()
