"""A temporary public link to one local file, for Meta to download.

Instagram only takes a video it fetches itself from a public URL (`video_url`)
— there is no upload of the bytes with Instagram Login, and it is also the one
documented way to post a trial reel. The engine runs on the person's computer,
so for the few minutes Meta takes to fetch the video:

- a tiny HTTP server on 127.0.0.1 serves **only that file**, under a random
  path (anything else is a 404 — the engine's own API is never exposed), and
- a Cloudflare quick tunnel (`cloudflared tunnel --url`, no account) gives it a
  random https://….trycloudflare.com address.

Both close as soon as the publish is done (or fails). `cloudflared` comes from
the PATH or is downloaded once from Cloudflare's GitHub releases into
`~/.auto-edit/bin/`.
"""
from __future__ import annotations

import os
import platform
import re
import secrets
import shutil
import stat
import subprocess
import tarfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable

from auto_edit import config as cfg

RELEASES = "https://github.com/cloudflare/cloudflared/releases/latest/download/"
URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
START_TIMEOUT = 60  # cloudflared printing its address
REACH_TIMEOUT = 90  # the new address answering from the internet (DNS)


class TunnelError(RuntimeError):
    """The temporary link could not be opened; the message says why."""


def _asset() -> str:
    system = platform.system()
    machine = platform.machine().lower()
    arm = machine in ("arm64", "aarch64")
    if system == "Darwin":
        return f"cloudflared-darwin-{'arm64' if arm else 'amd64'}.tgz"
    if system == "Windows":
        return "cloudflared-windows-amd64.exe"
    return f"cloudflared-linux-{'arm64' if arm else 'amd64'}"


def _bin_dir() -> Path:
    return cfg.home_dir() / "bin"


def installed() -> Path | None:
    """The cloudflared the tunnel would use, if there is one already."""
    override = os.environ.get("AUTO_EDIT_CLOUDFLARED")
    if override and Path(override).is_file():
        return Path(override)
    found = shutil.which("cloudflared")
    if found:
        return Path(found)
    local = _bin_dir() / ("cloudflared.exe" if platform.system() == "Windows" else "cloudflared")
    return local if local.is_file() else None


def ensure_cloudflared(log: Callable[[str], None] = lambda line: None) -> Path:
    """cloudflared, downloading it the first time (~30 MB)."""
    found = installed()
    if found is not None:
        return found
    asset = _asset()
    target = _bin_dir() / ("cloudflared.exe" if asset.endswith(".exe") else "cloudflared")
    target.parent.mkdir(parents=True, exist_ok=True)
    log("baixando o cloudflared (link temporário pro Instagram buscar o vídeo; só na primeira vez)…")
    partial = target.with_suffix(".part")
    try:
        with urllib.request.urlopen(RELEASES + asset, timeout=120) as resp, open(partial, "wb") as out:
            shutil.copyfileobj(resp, out)
        if asset.endswith(".tgz"):
            with tarfile.open(partial) as tar:
                member = next((m for m in tar.getmembers() if m.name.endswith("cloudflared") and m.isfile()), None)
                if member is None:
                    raise TunnelError("o pacote do cloudflared veio sem o executável")
                with tar.extractfile(member) as src, open(target, "wb") as out:
                    shutil.copyfileobj(src, out)
            partial.unlink(missing_ok=True)
        else:
            partial.replace(target)
    except (OSError, urllib.error.URLError, tarfile.TarError) as exc:
        partial.unlink(missing_ok=True)
        raise TunnelError(f"não deu pra baixar o cloudflared: {exc}") from None
    target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return target


def _handler(files: dict[str, Path], served: dict[str, int]):
    class OneFile(BaseHTTPRequestHandler):
        def log_message(self, *args) -> None:  # quiet: the job log says what matters
            pass

        def _target(self) -> Path | None:
            return files.get(self.path.split("?", 1)[0])

        def do_HEAD(self) -> None:  # noqa: N802 - http.server API
            self._send(head=True)

        def do_GET(self) -> None:  # noqa: N802 - http.server API
            self._send(head=False)

        def _send(self, head: bool) -> None:
            path = self._target()
            if path is None:
                self.send_error(404)
                return
            size = path.stat().st_size
            start, end = 0, size - 1
            match = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
            if match and (match.group(1) or match.group(2)):
                if match.group(1):
                    start = int(match.group(1))
                    end = int(match.group(2)) if match.group(2) else end
                else:  # suffix: the last N bytes
                    start = max(0, size - int(match.group(2)))
                end = min(end, size - 1)
                if start > end:
                    self.send_error(416)
                    return
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            else:
                self.send_response(200)
            self.send_header("Content-Type", "image/jpeg" if path.suffix == ".jpg" else "video/mp4")
            self.send_header("Content-Length", str(end - start + 1))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            if head:
                return
            with open(path, "rb") as fh:
                fh.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = fh.read(min(1 << 20, left))
                    if not chunk:
                        break
                    try:
                        self.wfile.write(chunk)
                    except (BrokenPipeError, ConnectionResetError):
                        return
                    left -= len(chunk)
                    served[self.path] = served.get(self.path, 0) + len(chunk)

    return OneFile


class Tunnel:
    """`with Tunnel({"video.mp4": path}) as t: t.url("video.mp4")`."""

    def __init__(
        self,
        files: dict[str, Path],
        *,
        log: Callable[[str], None] = lambda line: None,
        cloudflared: Path | None = None,
    ) -> None:
        token = secrets.token_urlsafe(24)
        self._routes = {f"/{token}/{name}": Path(p) for name, p in files.items()}
        self._names = {name: f"/{token}/{name}" for name in files}
        self.served: dict[str, int] = {}
        self._log = log
        self._cloudflared = cloudflared
        self._server: ThreadingHTTPServer | None = None
        self._proc: subprocess.Popen | None = None
        self.base: str | None = None

    def url(self, name: str) -> str:
        assert self.base, "tunnel not open"
        return self.base + self._names[name]

    def bytes_served(self, name: str) -> int:
        return self.served.get(self._names[name], 0)

    def __enter__(self) -> "Tunnel":
        try:
            self.open()
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def open(self) -> None:
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(self._routes, self.served))
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, name="ig-file-server", daemon=True).start()
        port = self._server.server_address[1]

        binary = self._cloudflared or ensure_cloudflared(self._log)
        self._log("abrindo um link temporário pro Instagram buscar o vídeo…")
        self._proc = subprocess.Popen(
            [str(binary), "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{port}"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
        )
        found: list[str] = []

        def read() -> None:
            for line in self._proc.stdout:  # keep draining, or cloudflared blocks on a full pipe
                if not found:
                    match = URL_RE.search(line)
                    if match:
                        found.append(match.group(0))

        threading.Thread(target=read, name="cloudflared-log", daemon=True).start()
        deadline = time.monotonic() + START_TIMEOUT
        while not found:
            if self._proc.poll() is not None:
                raise TunnelError("o cloudflared fechou antes de abrir o link (sem internet?)")
            if time.monotonic() > deadline:
                raise TunnelError("o cloudflared não abriu o link a tempo")
            time.sleep(0.2)
        self.base = found[0]
        self._wait_reachable()

    def _wait_reachable(self) -> None:
        """A fresh trycloudflare address takes a few seconds to resolve."""
        probe = self.base + next(iter(self._names.values()))
        deadline = time.monotonic() + REACH_TIMEOUT
        last = ""
        while time.monotonic() < deadline:
            try:
                req = urllib.request.Request(probe, method="HEAD")
                with urllib.request.urlopen(req, timeout=10) as resp:
                    if resp.status in (200, 206):
                        return
            except (OSError, urllib.error.URLError) as exc:
                last = str(exc)
            time.sleep(2)
        raise TunnelError(f"o link temporário não respondeu a tempo ({last or 'sem resposta'})")

    def close(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self._proc.kill()
        self._proc = None
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        self._server = None
