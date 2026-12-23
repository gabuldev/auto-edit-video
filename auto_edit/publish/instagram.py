"""Publicar Reels no Instagram, inclusive como **Reel de teste** (trial reel).

Cada pessoa usa o próprio app da Meta (como o client OAuth do YouTube), em
modo de desenvolvimento, com a própria conta profissional do Instagram. Dois
jeitos de conectar:

- **Instagram Login** (sem Página do Facebook): a pessoa gera o token no painel
  do app (Instagram → Configuração da API com login do Instagram → Gerar
  token), válido por 60 dias. O motor renova sozinho (`refresh_access_token`,
  não precisa do segredo do app) a cada uso, depois de 24 h.
- **Facebook Login** (Instagram ligado a uma Página): app id + segredo + um
  token do Graph API Explorer. O motor troca por um token longo e pega o token
  da Página, que não expira. O segredo só é usado nessa troca: não fica salvo.

Como o vídeo chega na Meta:

- `link`: a Meta baixa de um link temporário (`auto_edit.publish.tunnel`).
  Funciona nos dois logins e é o caminho documentado pro Reel de teste.
- `direct`: upload resumível do arquivo pra rupload.facebook.com. Só com
  Facebook Login. A doc diz que esse caminho não aceita outros parâmetros,
  então um Reel de teste no Facebook Login vai sempre por `link`.

Reel de teste: `trial_params.graduation_strategy` = MANUAL (você promove pro
perfil no app do Instagram) ou SS_PERFORMANCE (o Instagram promove se for bem).
Ele aparece só pra quem não te segue.
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from auto_edit import config as cfg
from auto_edit.publish import tunnel as tn
from auto_edit.publish.youtube import PublishError, _hashtag

GRAPH_VERSION = os.environ.get("AUTO_EDIT_META_GRAPH_VERSION", "v24.0")
IG_HOST = "https://graph.instagram.com"
FB_HOST = "https://graph.facebook.com"
RUPLOAD = "https://rupload.facebook.com/ig-api-upload"

TOKEN_NAME = "instagram.json"
CAPTION_MAX = 2200
HASHTAGS_MAX = 30
# Reels (IG User Media → Reel specifications)
MIN_SECONDS, MAX_SECONDS = 3, 15 * 60
MAX_BYTES = 300 * 1024 * 1024
TOKEN_DAYS = 60
REFRESH_AFTER = timedelta(hours=24)

TRIAL = {"off": None, "manual": "MANUAL", "auto": "SS_PERFORMANCE"}
METHODS = ("instagram", "facebook")
POLL_EVERY = 5.0
POLL_TIMEOUT = 15 * 60


class AuthError(RuntimeError):
    """Sem conexão válida com o Instagram; a mensagem diz o que fazer."""


class MetaError(RuntimeError):
    """A Graph API recusou o pedido (mensagem da Meta)."""


# ── HTTP ──────────────────────────────────────────────────────────────────────


def _graph_error(body: bytes, status: int) -> str:
    try:
        err = json.loads(body.decode("utf-8")).get("error") or {}
    except (ValueError, AttributeError):
        return f"HTTP {status}"
    msg = err.get("error_user_msg") or err.get("message") or f"HTTP {status}"
    code = err.get("code")
    return f"{msg} (código {code})" if code else msg


def http(method: str, url: str, *, params: dict | None = None, data: dict | None = None,
         headers: dict | None = None, body=None, timeout: float = 60) -> dict:
    """One Graph API call → the JSON answer, or MetaError with Meta's message.
    Tests replace this function."""
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    payload = body
    hdrs = dict(headers or {})
    if data is not None:
        payload = urllib.parse.urlencode(data).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/x-www-form-urlencoded")
    req = urllib.request.Request(url, data=payload, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        raise MetaError(_graph_error(exc.read(), exc.code)) from None
    except (urllib.error.URLError, OSError) as exc:
        raise MetaError(f"sem resposta da Meta: {exc}") from None
    try:
        return json.loads(raw.decode("utf-8")) if raw else {}
    except ValueError:
        raise MetaError("a Meta respondeu algo que não é JSON") from None


def _ig(path: str) -> str:
    return f"{IG_HOST}/{GRAPH_VERSION}/{path.lstrip('/')}"


def _fb(path: str) -> str:
    return f"{FB_HOST}/{GRAPH_VERSION}/{path.lstrip('/')}"


# ── Conexão ───────────────────────────────────────────────────────────────────


def token_path() -> Path:
    return cfg.tokens_dir() / TOKEN_NAME


def _now() -> datetime:
    return datetime.now(timezone.utc)


def load() -> dict | None:
    try:
        data = json.loads(token_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("method") not in METHODS or not data.get("token"):
        return None
    return data


def _save(data: dict) -> dict:
    path = token_path()
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    path.chmod(0o600)
    return data


def _expired(data: dict) -> bool:
    expires = data.get("expires_at")
    if not expires:
        return False  # the Page token (Facebook Login) has no expiry
    try:
        return datetime.fromisoformat(expires) <= _now()
    except ValueError:
        return False


def account() -> dict:
    """What Configurações and the Publicar card show (never the token)."""
    data = load()
    base = {"cloudflared": tn.installed() is not None}
    if data is None:
        return {**base, "connected": False, "needs_reconnect": False}
    expired = _expired(data)
    return {
        **base,
        "connected": not expired,
        "needs_reconnect": expired,
        "method": data["method"],
        "username": data.get("username"),
        "page": data.get("page_name"),
        "expires_at": data.get("expires_at"),
    }


def connect_instagram(token: str) -> dict:
    """Instagram Login: the 60-day token generated in the app's dashboard."""
    token = (token or "").strip()
    if not token:
        raise AuthError("Cole o token gerado no painel do app da Meta.")
    if token.startswith("EAA"):
        raise AuthError(
            "Esse token é do Facebook Login (começa com EAA). Use a opção "
            "'Pelo Facebook (Página)' ou gere o token em Instagram → Configuração da "
            "API com login do Instagram."
        )
    try:
        me = http("GET", _ig("me"), params={"fields": "user_id,username,account_type", "access_token": token})
    except MetaError as exc:
        raise AuthError(f"o Instagram recusou esse token: {exc}") from None
    if not me.get("user_id"):
        raise AuthError("o Instagram não devolveu a conta desse token")
    if me.get("account_type") and me["account_type"] not in ("BUSINESS", "MEDIA_CREATOR"):
        raise AuthError("Publicar pela API só funciona em conta profissional (Criador de conteúdo ou Empresa).")
    expires = _now() + timedelta(days=TOKEN_DAYS)
    data = {
        "method": "instagram",
        "token": token,
        "ig_user_id": str(me["user_id"]),
        "username": me.get("username"),
        "connected_at": _now().isoformat(),
        "refreshed_at": _now().isoformat(),
        "expires_at": expires.isoformat(),
    }
    _save(data)
    refresh(data, force=True)  # a dashboard token is often >24h old already: get the real expiry
    return account()


def connect_facebook(app_id: str, app_secret: str, user_token: str, page_id: str | None = None) -> dict:
    """Facebook Login: exchange the Graph API Explorer token for a Page token.

    Raises AuthError, or `PageChoice` when several Pages have an Instagram and
    no `page_id` says which.
    """
    app_id, app_secret, user_token = (app_id or "").strip(), (app_secret or "").strip(), (user_token or "").strip()
    if not (app_id and app_secret and user_token):
        raise AuthError("Preencha o ID do app, a chave secreta e o token do Graph API Explorer.")
    try:
        long_lived = http("GET", _fb("oauth/access_token"), params={
            "grant_type": "fb_exchange_token", "client_id": app_id,
            "client_secret": app_secret, "fb_exchange_token": user_token,
        })["access_token"]
        pages = http("GET", _fb("me/accounts"), params={
            "fields": "id,name,access_token,instagram_business_account{id,username}",
            "access_token": long_lived, "limit": 100,
        }).get("data") or []
    except (MetaError, KeyError) as exc:
        raise AuthError(f"a Meta recusou: {exc}") from None
    with_ig = [p for p in pages if (p.get("instagram_business_account") or {}).get("id")]
    if not with_ig:
        raise AuthError(
            "Nenhuma Página sua tem um Instagram profissional ligado (ou faltou a permissão "
            "pages_show_list / instagram_basic no token)."
        )
    if page_id:
        with_ig = [p for p in with_ig if str(p.get("id")) == str(page_id)]
        if not with_ig:
            raise AuthError("essa Página não tem Instagram ligado")
    elif len(with_ig) > 1:
        raise PageChoice([
            {"id": p["id"], "name": p.get("name"), "username": p["instagram_business_account"].get("username")}
            for p in with_ig
        ])
    page = with_ig[0]
    ig = page["instagram_business_account"]
    _save({
        "method": "facebook",
        "token": page["access_token"],
        "ig_user_id": str(ig["id"]),
        "username": ig.get("username"),
        "page_id": str(page["id"]),
        "page_name": page.get("name"),
        "connected_at": _now().isoformat(),
    })
    return account()


class PageChoice(AuthError):
    """Several Pages with an Instagram: the caller picks one (`pages`)."""

    def __init__(self, pages: list[dict]) -> None:
        super().__init__("Escolha qual Página (e Instagram) usar.")
        self.pages = pages


def refresh(data: dict | None = None, *, force: bool = False) -> dict | None:
    """Keep an Instagram Login token alive: refreshed once a day of use.

    Meta only refreshes a token that is ≥24h old and still valid; anything
    else just keeps the current one (no error: it still works until it expires).
    """
    data = data or load()
    if data is None or data["method"] != "instagram" or _expired(data):
        return data
    last = data.get("refreshed_at")
    try:
        recent = last and _now() - datetime.fromisoformat(last) < REFRESH_AFTER
    except ValueError:
        recent = False
    if recent and not force:
        return data
    try:
        res = http("GET", f"{IG_HOST}/refresh_access_token",
                   params={"grant_type": "ig_refresh_token", "access_token": data["token"]})
    except MetaError:
        return data
    if res.get("access_token"):
        data["token"] = res["access_token"]
        data["refreshed_at"] = _now().isoformat()
        if res.get("expires_in"):
            data["expires_at"] = (_now() + timedelta(seconds=int(res["expires_in"]))).isoformat()
        _save(data)
    return data


def disconnect() -> None:
    token_path().unlink(missing_ok=True)


def credentials() -> dict:
    """The saved connection, refreshed if due; AuthError if there's none."""
    data = refresh()
    if data is None:
        raise AuthError("Instagram não conectado. Conecte em Configurações → Instagram.")
    if _expired(data):
        raise AuthError("O token do Instagram venceu. Gere outro no painel da Meta e conecte de novo.")
    return data


# ── Legenda ───────────────────────────────────────────────────────────────────


def default_caption(pipeline: dict, metadata: dict | None) -> str:
    """A caption from what the `metadata` stage wrote (hook + hashtags)."""
    m = metadata or {}
    if pipeline.get("type") == "short":
        text = m.get("hook") or m.get("short_title") or ""
        tags = m.get("hashtags") or []
    else:
        text = m.get("youtube_title") or ""
        tags = m.get("tags") or []
    tags = [_hashtag(str(t)) for t in tags if str(t).strip()][:HASHTAGS_MAX]
    return "\n\n".join(x for x in (str(text).strip(), " ".join(tags)) if x)[:CAPTION_MAX]


def check_caption(caption: str) -> str:
    caption = (caption or "").strip()
    if len(caption) > CAPTION_MAX:
        raise PublishError(f"a legenda passa de {CAPTION_MAX} caracteres")
    if caption.count("#") > HASHTAGS_MAX:
        raise PublishError(f"o Instagram aceita no máximo {HASHTAGS_MAX} hashtags")
    return caption


# ── Vídeo ─────────────────────────────────────────────────────────────────────


def _moov_first(path: Path) -> bool:
    """MP4 with the `moov` atom before `mdat` (Reels requirement)."""
    with open(path, "rb") as fh:
        while True:
            head = fh.read(8)
            if len(head) < 8:
                return False
            size = int.from_bytes(head[:4], "big")
            kind = head[4:8]
            if kind == b"moov":
                return True
            if kind == b"mdat":
                return False
            if size == 1:
                size = int.from_bytes(fh.read(8), "big") - 8
            elif size == 0:
                return False
            fh.seek(size - 8, 1)


def ready_video(video: Path, workdir: Path, *, run=None) -> Path:
    """The video as Reels wants it: `moov` up front (a copy if not)."""
    if _moov_first(video):
        return video
    import subprocess

    out = workdir / "instagram_upload.mp4"
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(video), "-c", "copy", "-movflags", "+faststart", str(out)]
    result = (run or subprocess.run)(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise PublishError(f"não deu pra preparar o vídeo pro Instagram: {result.stderr.strip()[-300:]}")
    return out


def check_video(video: Path, duration: float | None) -> str | None:
    """Why this video can't be a Reel, or None."""
    size = video.stat().st_size
    if size > MAX_BYTES:
        return f"o Instagram aceita Reels de até 300 MB (este tem {size / 1048576:.0f} MB)"
    if duration is not None and duration < MIN_SECONDS:
        return "o Reel precisa ter pelo menos 3 segundos"
    if duration is not None and duration > MAX_SECONDS:
        return "o Reel pode ter no máximo 15 minutos"
    return None


# ── Publicar ──────────────────────────────────────────────────────────────────


def _container_params(caption: str, trial: str, share_to_feed: bool) -> dict:
    params = {"media_type": "REELS", "caption": caption}
    graduation = TRIAL.get(trial or "off")
    if graduation:
        params["trial_params"] = json.dumps({"graduation_strategy": graduation})
    else:
        params["share_to_feed"] = "true" if share_to_feed else "false"
    return params


def _wait_ready(api: Callable[[str], str], container: str, token: str, *, sleep=None,
                on_tick: Callable[[str], None] = lambda status: None) -> None:
    sleep = sleep or time.sleep
    deadline = time.monotonic() + POLL_TIMEOUT
    while True:
        res = http("GET", api(container), params={"fields": "status_code,status", "access_token": token})
        code = res.get("status_code")
        on_tick(code or "")
        if code == "FINISHED":
            return
        if code in ("ERROR", "EXPIRED"):
            raise PublishError(f"o Instagram não conseguiu processar o vídeo: {res.get('status') or code}")
        if time.monotonic() > deadline:
            raise PublishError("o Instagram demorou demais pra processar o vídeo (passou de 15 min)")
        sleep(POLL_EVERY)


class _Progress:
    """A file object that reports how much of it was read (upload progress)."""

    def __init__(self, path: Path, on_progress: Callable[[float], None]) -> None:
        self._fh = open(path, "rb")
        self._size = path.stat().st_size
        self._read = 0
        self._cb = on_progress

    def read(self, n: int = -1) -> bytes:
        chunk = self._fh.read(n)
        self._read += len(chunk)
        self._cb(min(1.0, self._read / max(1, self._size)))
        return chunk

    def close(self) -> None:
        self._fh.close()


def publish(
    video: Path,
    *,
    caption: str,
    trial: str = "off",
    share_to_feed: bool = True,
    cover: Path | None = None,
    transport: str | None = None,
    log: Callable[[str], None] = lambda line: None,
    on_progress: Callable[[float], None] = lambda frac: None,
    open_tunnel: Callable[..., tn.Tunnel] = tn.Tunnel,
    sleep=None,
) -> dict:
    """Send a Reel and publish it. Returns {media_id, permalink, transport, trial}.

    `transport`: "link" (Meta downloads it) or "direct" (upload, Facebook Login
    only). None picks: direct on Facebook Login unless it's a trial reel.
    """
    if trial not in TRIAL:
        raise PublishError(f"Reel de teste inválido: {trial!r} (off, manual ou auto)")
    creds = credentials()
    method, token, ig_id = creds["method"], creds["token"], creds["ig_user_id"]
    if transport is None:
        transport = "direct" if method == "facebook" and trial == "off" else "link"
    if transport == "direct" and method != "facebook":
        raise PublishError("o envio direto do arquivo só existe no Facebook Login; use o link temporário")
    if transport == "direct" and trial != "off":
        raise PublishError("o Reel de teste só vai pelo link temporário (a Meta não aceita no envio direto)")
    api = _fb if method == "facebook" else _ig
    params = _container_params(caption, trial, share_to_feed)

    def status(code: str) -> None:
        if code == "IN_PROGRESS":
            log("o Instagram está processando o vídeo…")

    try:
        if transport == "direct":
            res = http("POST", api(f"{ig_id}/media"),
                       data={**params, "upload_type": "resumable", "access_token": token})
            container, uri = res["id"], res.get("uri") or f"{RUPLOAD}/{GRAPH_VERSION}/{res['id']}"
            size = video.stat().st_size
            log(f"enviando {video.name} ({size / 1048576:.0f} MB) pro Instagram…")
            body = _Progress(video, on_progress)
            try:
                http("POST", uri, body=body, timeout=600, headers={
                    "Authorization": f"OAuth {token}", "offset": "0", "file_size": str(size),
                    "Content-Length": str(size), "Content-Type": "application/octet-stream",
                })
            finally:
                body.close()
            on_progress(1.0)
            _wait_ready(api, container, token, sleep=sleep, on_tick=status)
        else:
            files = {"video.mp4": video}
            if cover is not None:
                files["cover.jpg"] = cover
            with open_tunnel(files, log=log) as link:
                payload = {**params, "video_url": link.url("video.mp4"), "access_token": token}
                if cover is not None:
                    payload["cover_url"] = link.url("cover.jpg")
                container = http("POST", api(f"{ig_id}/media"), data=payload)["id"]
                log("o Instagram está baixando o vídeo…")
                size = max(1, video.stat().st_size)

                def tick(code: str) -> None:
                    on_progress(min(0.99, link.bytes_served("video.mp4") / size))
                    status(code)

                _wait_ready(api, container, token, sleep=sleep, on_tick=tick)
            on_progress(1.0)
        media_id = http("POST", api(f"{ig_id}/media_publish"),
                        data={"creation_id": container, "access_token": token})["id"]
        try:
            permalink = http("GET", api(media_id), params={"fields": "permalink", "access_token": token}).get("permalink")
        except MetaError:
            permalink = None
    except MetaError as exc:
        raise PublishError(f"o Instagram recusou: {exc}") from None
    except tn.TunnelError as exc:
        raise PublishError(str(exc)) from None
    except KeyError:
        raise PublishError("a Meta respondeu sem o id esperado") from None
    return {
        "media_id": str(media_id),
        "permalink": permalink,
        "transport": transport,
        "trial": trial,
        "username": creds.get("username"),
    }


def on_instagram(entries: list[dict]) -> list[dict]:
    return [e for e in entries if e.get("media_id")]


def cover_jpeg(path: Path, workdir: Path) -> Path:
    """The cover as JPEG ≤ 8 MB (Reels cover spec)."""
    from PIL import Image

    out = workdir / "instagram_cover.jpg"
    with Image.open(path) as img:
        rgb = img.convert("RGB")
        for quality in (90, 80, 70):
            rgb.save(out, "JPEG", quality=quality, optimize=True)
            if out.stat().st_size <= 8 * 1024 * 1024:
                return out
    raise PublishError("a capa não coube em 8 MB")


def expires_soon(acct: dict, days: int = 7) -> bool:
    exp = acct.get("expires_at")
    if not exp:
        return False
    try:
        return datetime.fromisoformat(exp) - _now() < timedelta(days=days)
    except ValueError:
        return False
