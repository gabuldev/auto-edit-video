"""Instagram no motor e na API: card Publicar, job e rotas de conexão."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from auto_edit import api, engine
from auto_edit.publish import instagram as ig
from auto_edit.publish import youtube as yt


def _done_ws(root: Path, wid="vid", vtype="short", stage="done"):
    ws = root / wid
    ws.mkdir(parents=True)
    (ws / "pipeline.json").write_text(json.dumps({
        "video_name": wid, "type": vtype, "language": "pt", "current_stage": stage,
        "created_at": "2026-01-01T00:00:00+00:00", "stages": {},
    }))
    (ws / "metadata.json").write_text(json.dumps({"hook": "Olha isso", "hashtags": ["tech"]}))
    out = root / "output"
    out.mkdir(exist_ok=True)
    (out / f"{wid}_final.mp4").write_bytes((8).to_bytes(4, "big") + b"moov" + b"\0" * 64)
    return ws


@pytest.fixture
def lib(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "library_root", lambda: tmp_path)
    monkeypatch.setenv("AUTO_EDIT_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(engine, "_video_seconds", lambda path: 30.0)
    return tmp_path


def _connected(monkeypatch):
    monkeypatch.setattr(ig, "account", lambda: {"connected": True, "needs_reconnect": False, "cloudflared": True,
                                                 "method": "instagram", "username": "gabul.dev"})


def test_publish_card_has_the_instagram_part(lib):
    _done_ws(lib)
    st = engine.publish_state("vid")["instagram"]
    assert st["defaults"] == {"caption": "Olha isso\n\n#tech", "trial": "off", "share_to_feed": True}
    assert st["problem"] is None and st["published"] == []
    assert st["account"]["connected"] is False


def test_a_too_long_video_says_why(lib, monkeypatch):
    _done_ws(lib)
    monkeypatch.setattr(engine, "_video_seconds", lambda path: 20 * 60.0)
    assert "15 minutos" in engine.publish_state("vid")["instagram"]["problem"]


def test_publishing_needs_a_connection(lib):
    _done_ws(lib)
    with pytest.raises(ig.PublishError, match="não conectado"):
        engine.JobManager().publish_instagram("vid", {})


def test_second_publish_needs_force(lib, monkeypatch):
    ws = _done_ws(lib)
    _connected(monkeypatch)
    yt.add_record(ws, "instagram", {"media_id": "m1"})
    with pytest.raises(ig.PublishError, match="já foi publicado"):
        engine.prepare_publish_instagram("vid", {})
    assert engine.prepare_publish_instagram("vid", {}, force=True)["trial"] == "off"


def test_bad_trial_value_is_refused(lib, monkeypatch):
    _done_ws(lib)
    _connected(monkeypatch)
    with pytest.raises(ig.PublishError, match="Reel de teste"):
        engine.prepare_publish_instagram("vid", {"trial": "sim"})


def test_run_records_the_trial_reel_and_emits(lib, monkeypatch):
    ws = _done_ws(lib)
    _connected(monkeypatch)
    job = engine.prepare_publish_instagram("vid", {"trial": "manual", "caption": "teste"})
    got = {}

    def fake_publish(video, **kw):
        got.update(kw)
        kw["on_progress"](0.5)
        kw["on_progress"](1.0)
        return {"media_id": "m9", "permalink": "https://www.instagram.com/reel/x/", "transport": "link",
                "trial": kw["trial"], "username": "gabul.dev"}

    evs = []
    entry = engine.run_publish_instagram(emit=evs.append, publish=fake_publish, **job)
    assert got["trial"] == "manual" and got["caption"] == "teste"
    assert entry["share_to_feed"] is False  # a trial reel is not on the grid
    assert [e["pct"] for e in evs if e["type"] == "progress"] == [50, 100]
    assert any("só pra quem não te segue" in e.get("line", "") for e in evs)
    assert evs[-1]["type"] == "done" and evs[-1]["url"] == "https://www.instagram.com/reel/x/"
    assert yt.read_record(ws)["instagram"][0]["media_id"] == "m9"


class TestRoutes:
    def _client(self):
        pytest.importorskip("flask")
        return api.create_app(engine.JobManager()).test_client()

    def test_account_never_returns_the_token(self, lib, monkeypatch):
        monkeypatch.setattr(ig, "http", lambda *a, **k: (
            {"user_id": "1", "username": "u", "account_type": "BUSINESS"} if a[1].endswith("/me")
            else {"access_token": "IGQ-2", "expires_in": 100}))
        c = self._client()
        r = c.put("/api/publish/instagram/token", json={"token": "IGQ-1"})
        assert r.status_code == 200 and r.get_json()["username"] == "u"
        body = c.get("/api/publish/instagram").get_json()
        assert body["connected"] and "IGQ" not in json.dumps(body)
        assert c.post("/api/publish/instagram/disconnect").get_json()["connected"] is False

    def test_token_error_is_400(self, lib):
        r = self._client().put("/api/publish/instagram/token", json={"token": ""})
        assert r.status_code == 400 and "Cole o token" in r.get_json()["error"]

    def test_several_pages_is_409_with_the_list(self, lib, monkeypatch):
        def choose(*a, **k):
            raise ig.PageChoice([{"id": "p1", "name": "A", "username": "a"}, {"id": "p2", "name": "B", "username": "b"}])

        monkeypatch.setattr(ig, "connect_facebook", choose)
        r = self._client().put("/api/publish/instagram/facebook",
                               json={"app_id": "1", "app_secret": "s", "user_token": "t"})
        assert r.status_code == 409 and [p["id"] for p in r.get_json()["pages"]] == ["p1", "p2"]

    def test_publish_not_connected_is_400(self, lib):
        _done_ws(lib)
        r = self._client().post("/api/videos/vid/publish/instagram", json={"trial": "auto"})
        assert r.status_code == 400 and "conectado" in r.get_json()["error"]

    def test_bad_transport_is_400(self, lib):
        _done_ws(lib)
        r = self._client().post("/api/videos/vid/publish/instagram", json={"transport": "ftp"})
        assert r.status_code == 400

    def test_publish_starts_a_job(self, lib, monkeypatch):
        _done_ws(lib)
        _connected(monkeypatch)
        monkeypatch.setattr(ig, "publish", lambda video, **kw: {"media_id": "m1", "permalink": None,
                                                                 "transport": "link", "trial": "off"})
        r = self._client().post("/api/videos/vid/publish/instagram", json={"caption": "oi"})
        assert r.status_code == 202 and r.get_json()["video_id"] == "vid"
