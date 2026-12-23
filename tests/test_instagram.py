"""Publicar Reels no Instagram (e Reel de teste), com a Meta e o túnel falsos."""
import json
import sys
import threading
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from auto_edit.publish import instagram as ig
from auto_edit.publish import tunnel as tn


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTO_EDIT_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(ig.time, "sleep", lambda s: None)
    return tmp_path


class FakeMeta:
    """Answers Graph API calls by (method, path-suffix); records each call."""

    def __init__(self, routes: dict):
        self.routes = routes
        self.calls: list[dict] = []

    def __call__(self, method, url, *, params=None, data=None, headers=None, body=None, timeout=60):
        if body is not None and hasattr(body, "read"):
            sent = b""
            while chunk := body.read(1 << 16):
                sent += chunk
            body = sent
        self.calls.append({"method": method, "url": url, "params": params or {}, "data": data or {},
                           "headers": headers or {}, "body": body})
        for (m, suffix), answer in self.routes.items():
            if m == method and url.split("?")[0].endswith(suffix):
                result = answer(self.calls[-1]) if callable(answer) else answer
                if isinstance(result, Exception):
                    raise result
                return result
        raise AssertionError(f"unexpected call {method} {url}")

    def find(self, method, suffix):
        return [c for c in self.calls if c["method"] == method and c["url"].endswith(suffix)]


def _connect_instagram(monkeypatch, extra: dict | None = None):
    meta = FakeMeta({
        ("GET", "/me"): {"user_id": "17841", "username": "gabul.dev", "account_type": "MEDIA_CREATOR"},
        ("GET", "/refresh_access_token"): {"access_token": "IGQ-new", "expires_in": 5184000},
        **(extra or {}),
    })
    monkeypatch.setattr(ig, "http", meta)
    ig.connect_instagram("IGQ-dashboard")
    return meta


class FakeTunnel:
    opened: list["FakeTunnel"] = []

    def __init__(self, files, *, log=lambda line: None):
        self.files = files
        self.closed = False
        FakeTunnel.opened.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.closed = True

    def url(self, name):
        return f"https://fake.trycloudflare.com/tok/{name}"

    def bytes_served(self, name):
        return self.files[name].stat().st_size


@pytest.fixture
def video(tmp_path):
    path = tmp_path / "reel.mp4"
    # ftyp + moov before mdat: what Reels wants
    path.write_bytes((16).to_bytes(4, "big") + b"ftypisom" + b"\0" * 4
                     + (8).to_bytes(4, "big") + b"moov"
                     + (12).to_bytes(4, "big") + b"mdat" + b"abcd")
    return path


# ── Conexão ───────────────────────────────────────────────────────────────────


def test_instagram_login_saves_the_account_and_refreshes_the_token(monkeypatch):
    meta = _connect_instagram(monkeypatch)
    acct = ig.account()
    assert acct["connected"] and acct["method"] == "instagram" and acct["username"] == "gabul.dev"
    saved = json.loads(ig.token_path().read_text())
    assert saved["token"] == "IGQ-new"  # refreshed right away: the real expiry
    assert "token" not in acct
    assert meta.find("GET", "/me")[0]["params"]["access_token"] == "IGQ-dashboard"
    if sys.platform != "win32":  # Windows has no POSIX permission bits
        assert oct(ig.token_path().stat().st_mode & 0o777) == "0o600"


def test_a_personal_account_cant_publish(monkeypatch):
    monkeypatch.setattr(ig, "http", FakeMeta({("GET", "/me"): {"user_id": "1", "account_type": "PERSONAL"}}))
    with pytest.raises(ig.AuthError, match="conta profissional"):
        ig.connect_instagram("IGQ")


def test_a_facebook_token_in_the_instagram_field_says_where_it_goes():
    with pytest.raises(ig.AuthError, match="Facebook Login"):
        ig.connect_instagram("EAAGm0PX4ZCps")


def test_a_rejected_token_says_why(monkeypatch):
    monkeypatch.setattr(ig, "http", FakeMeta({("GET", "/me"): ig.MetaError("Invalid OAuth access token (código 190)")}))
    with pytest.raises(ig.AuthError, match="Invalid OAuth"):
        ig.connect_instagram("IGQ-bad")
    assert not ig.account()["connected"]


def test_refresh_only_once_a_day(monkeypatch):
    meta = _connect_instagram(monkeypatch)
    ig.credentials()
    assert len(meta.find("GET", "/refresh_access_token")) == 1
    data = json.loads(ig.token_path().read_text())
    data["refreshed_at"] = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    ig.token_path().write_text(json.dumps(data))
    ig.credentials()
    assert len(meta.find("GET", "/refresh_access_token")) == 2


def test_an_expired_token_asks_to_reconnect(monkeypatch):
    _connect_instagram(monkeypatch)
    data = json.loads(ig.token_path().read_text())
    data["expires_at"] = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    ig.token_path().write_text(json.dumps(data))
    assert ig.account()["needs_reconnect"] and not ig.account()["connected"]
    with pytest.raises(ig.AuthError, match="venceu"):
        ig.credentials()


def _facebook(pages):
    return FakeMeta({
        ("GET", "/oauth/access_token"): {"access_token": "EAA-long"},
        ("GET", "/me/accounts"): {"data": pages},
    })


PAGE = {"id": "p1", "name": "Gabul", "access_token": "EAA-page",
        "instagram_business_account": {"id": "17841", "username": "gabul.dev"}}


def test_facebook_login_keeps_the_page_token_and_not_the_secret(monkeypatch):
    meta = _facebook([{"id": "p0", "name": "Sem IG", "access_token": "x"}, PAGE])
    monkeypatch.setattr(ig, "http", meta)
    acct = ig.connect_facebook("123", "s3cr3t", "EAA-short")
    assert acct["method"] == "facebook" and acct["page"] == "Gabul" and acct["expires_at"] is None
    saved = ig.token_path().read_text()
    assert "EAA-page" in saved and "s3cr3t" not in saved and "EAA-short" not in saved
    assert meta.find("GET", "/oauth/access_token")[0]["params"]["grant_type"] == "fb_exchange_token"


def test_several_pages_with_instagram_ask_which(monkeypatch):
    other = {**PAGE, "id": "p2", "name": "Outra", "instagram_business_account": {"id": "9", "username": "outra"}}
    monkeypatch.setattr(ig, "http", _facebook([PAGE, other]))
    with pytest.raises(ig.PageChoice) as exc:
        ig.connect_facebook("123", "s", "t")
    assert [p["id"] for p in exc.value.pages] == ["p1", "p2"]
    assert ig.connect_facebook("123", "s", "t", page_id="p2")["username"] == "outra"


def test_no_page_with_instagram_says_so(monkeypatch):
    monkeypatch.setattr(ig, "http", _facebook([]))
    with pytest.raises(ig.AuthError, match="Nenhuma Página"):
        ig.connect_facebook("123", "s", "t")


# ── Publicar ──────────────────────────────────────────────────────────────────


def _publish_routes(status=("IN_PROGRESS", "FINISHED")):
    codes = iter(status)
    return {
        ("POST", "/17841/media"): {"id": "c1", "uri": "https://rupload.facebook.com/ig-api-upload/v24.0/c1"},
        ("POST", "/ig-api-upload/v24.0/c1"): {"success": True},
        ("GET", "/c1"): lambda call: {"status_code": next(codes)},
        ("POST", "/17841/media_publish"): {"id": "m9"},
        ("GET", "/m9"): {"permalink": "https://www.instagram.com/reel/abc/"},
    }


def test_reel_through_the_temporary_link(monkeypatch, video):
    meta = _connect_instagram(monkeypatch, _publish_routes())
    FakeTunnel.opened.clear()
    res = ig.publish(video, caption="oi #teste", open_tunnel=FakeTunnel)
    assert res == {"media_id": "m9", "permalink": "https://www.instagram.com/reel/abc/",
                   "transport": "link", "trial": "off", "username": "gabul.dev"}
    created = meta.find("POST", "/17841/media")[0]
    assert created["url"].startswith("https://graph.instagram.com/")
    assert created["data"]["media_type"] == "REELS"
    assert created["data"]["video_url"] == "https://fake.trycloudflare.com/tok/video.mp4"
    assert created["data"]["share_to_feed"] == "true"
    assert "trial_params" not in created["data"]
    assert FakeTunnel.opened[-1].closed  # the link is gone once Meta has the video
    assert meta.find("POST", "/media_publish")[0]["data"]["creation_id"] == "c1"


@pytest.mark.parametrize("trial, strategy", [("manual", "MANUAL"), ("auto", "SS_PERFORMANCE")])
def test_trial_reel_sends_the_graduation_strategy(monkeypatch, video, trial, strategy):
    meta = _connect_instagram(monkeypatch, _publish_routes())
    res = ig.publish(video, caption="teste", trial=trial, open_tunnel=FakeTunnel)
    created = meta.find("POST", "/17841/media")[0]["data"]
    assert json.loads(created["trial_params"]) == {"graduation_strategy": strategy}
    assert "share_to_feed" not in created
    assert res["trial"] == trial


def test_facebook_login_uploads_the_file_directly(monkeypatch, video):
    meta = _facebook([PAGE])
    meta.routes.update(_publish_routes())
    monkeypatch.setattr(ig, "http", meta)
    ig.connect_facebook("123", "s", "t")
    seen = []
    res = ig.publish(video, caption="oi", on_progress=seen.append, open_tunnel=FakeTunnel)
    assert res["transport"] == "direct"
    created = meta.find("POST", "/17841/media")[0]
    assert created["url"].startswith("https://graph.facebook.com/")
    assert created["data"]["upload_type"] == "resumable" and "video_url" not in created["data"]
    upload = meta.find("POST", "/ig-api-upload/v24.0/c1")[0]
    assert upload["body"] == video.read_bytes()
    assert upload["headers"]["Authorization"] == "OAuth EAA-page"
    assert upload["headers"]["file_size"] == str(video.stat().st_size)
    assert seen[-1] == 1.0


def test_facebook_login_trial_reel_goes_through_the_link(monkeypatch, video):
    meta = _facebook([PAGE])
    meta.routes.update(_publish_routes())
    monkeypatch.setattr(ig, "http", meta)
    ig.connect_facebook("123", "s", "t")
    res = ig.publish(video, caption="oi", trial="manual", open_tunnel=FakeTunnel)
    assert res["transport"] == "link"
    assert "video_url" in meta.find("POST", "/17841/media")[0]["data"]


def test_direct_upload_needs_facebook_login(monkeypatch, video):
    _connect_instagram(monkeypatch)
    with pytest.raises(ig.PublishError, match="Facebook Login"):
        ig.publish(video, caption="x", transport="direct", open_tunnel=FakeTunnel)


def test_meta_failing_to_process_the_video_is_an_error_and_closes_the_link(monkeypatch, video):
    meta = _connect_instagram(monkeypatch, _publish_routes(status=("ERROR",)))
    FakeTunnel.opened.clear()
    with pytest.raises(ig.PublishError, match="não conseguiu processar"):
        ig.publish(video, caption="x", open_tunnel=FakeTunnel)
    assert FakeTunnel.opened[-1].closed
    assert not meta.find("POST", "/media_publish")


def test_not_connected_says_where_to_connect(video):
    with pytest.raises(ig.AuthError, match="Configurações → Instagram"):
        ig.publish(video, caption="x", open_tunnel=FakeTunnel)


# ── Legenda e vídeo ───────────────────────────────────────────────────────────


def test_default_caption_from_the_short_metadata():
    caption = ig.default_caption({"type": "short"}, {"hook": "Olha isso", "hashtags": ["tech", "#dev tips"]})
    assert caption == "Olha isso\n\n#tech #devtips"


def test_caption_limits():
    with pytest.raises(ig.PublishError, match="2200"):
        ig.check_caption("a" * 2201)
    with pytest.raises(ig.PublishError, match="30 hashtags"):
        ig.check_caption(" ".join(f"#t{i}" for i in range(31)))


def test_video_limits(video):
    assert ig.check_video(video, 30.0) is None
    assert "3 segundos" in ig.check_video(video, 2.0)
    assert "15 minutos" in ig.check_video(video, 16 * 60)


def test_moov_at_the_end_gets_a_faststart_copy(tmp_path, video):
    assert ig.ready_video(video, tmp_path) == video
    late = tmp_path / "late.mp4"
    late.write_bytes((12).to_bytes(4, "big") + b"mdat" + b"abcd" + (8).to_bytes(4, "big") + b"moov")
    ran = []

    class Done:
        returncode = 0
        stderr = ""

    out = ig.ready_video(late, tmp_path, run=lambda cmd, **kw: ran.append(cmd) or Done())
    assert out.name == "instagram_upload.mp4"
    assert "+faststart" in ran[0]


# ── Túnel: só o arquivo pedido sai pela internet ─────────────────────────────


def test_the_file_server_serves_only_that_file_with_ranges(tmp_path):
    path = tmp_path / "v.mp4"
    path.write_bytes(b"0123456789")
    served: dict = {}
    server = ThreadingHTTPServer(("127.0.0.1", 0), tn._handler({"/tok/video.mp4": path}, served))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        assert urllib.request.urlopen(f"{base}/tok/video.mp4").read() == b"0123456789"
        req = urllib.request.Request(f"{base}/tok/video.mp4", headers={"Range": "bytes=2-4"})
        with urllib.request.urlopen(req) as resp:
            assert resp.status == 206 and resp.read() == b"234"
        for other in ("/api/health", "/tok/", "/video.mp4", "/tok/../v.mp4"):
            with pytest.raises(urllib.error.HTTPError) as exc:
                urllib.request.urlopen(base + other)
            assert exc.value.code == 404
    finally:
        server.shutdown()
        server.server_close()
    assert served["/tok/video.mp4"] == 13


def test_tunnel_routes_are_random(tmp_path):
    a = tn.Tunnel({"video.mp4": tmp_path / "v.mp4"})
    b = tn.Tunnel({"video.mp4": tmp_path / "v.mp4"})
    assert a._names["video.mp4"] != b._names["video.mp4"]
    assert len(a._names["video.mp4"].split("/")[1]) >= 24


def test_cloudflared_from_the_path_wins(monkeypatch, tmp_path):
    fake = tmp_path / "cloudflared"
    fake.write_text("")
    monkeypatch.setenv("AUTO_EDIT_CLOUDFLARED", str(fake))
    assert tn.installed() == fake
    assert tn.ensure_cloudflared() == fake


@pytest.mark.skipif(sys.platform == "win32", reason="the fake cloudflared is a shell script")
def test_the_tunnel_closes_when_cloudflared_dies(tmp_path):
    script = tmp_path / "cloudflared"
    script.write_text("#!/bin/sh\necho 'no internet'\nexit 1\n")
    script.chmod(0o755)
    path = tmp_path / "v.mp4"
    path.write_bytes(b"x")
    with pytest.raises(tn.TunnelError, match="fechou"):
        with tn.Tunnel({"video.mp4": path}, cloudflared=Path(script)):
            pass
