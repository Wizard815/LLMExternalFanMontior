"""Argos watcher against a fake Argos on a real socket."""
import json
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("SETTINGS_PATH", os.path.join(tempfile.mkdtemp(), "settings.json"))

import models  # noqa: E402

PAGES = {}
SEEN = []


class Fake(BaseHTTPRequestHandler):
    def do_GET(self):
        SEEN.append((self.path, self.headers.get("Authorization")))
        if self.path not in PAGES:
            self.send_response(404); self.end_headers(); return
        code, body = PAGES[self.path]
        self.send_response(code); self.send_header("Content-Type", "application/json"); self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def log_message(self, *a):
        pass


def serve():
    srv = HTTPServer(("127.0.0.1", 0), Fake)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_port}"


def test_argos_poll_reads_running_and_inflight_with_the_key(monkeypatch):
    monkeypatch.setattr(models, "API_KEY", "k1")
    srv, url = serve()
    PAGES.clear(); SEEN.clear()
    PAGES["/running"] = (200, {"running": [{"model": "gemma4", "state": "ready"}]})
    PAGES["/api/inflight"] = (200, {"requests": [{"model": "gemma4"}]})
    f = models.poll_once(url, {})
    assert f["busy"] and f["inflight"] == 1 and f["models"] == [{"model": "gemma4", "state": "ready"}]
    assert ("/running", "Bearer k1") in SEEN
    srv.shutdown()


def test_llama_swap_without_inflight_and_wrong_url(monkeypatch):
    monkeypatch.setattr(models, "API_KEY", "")
    srv, url = serve()
    PAGES.clear()
    PAGES["/running"] = (200, {"running": []})
    f = models.poll_once(url, {})
    assert f["idle"] and f["has_inflight_api"] is False
    PAGES.clear()
    try:
        models.poll_once(url, {}); assert False
    except RuntimeError as e:
        assert "argos_url" in str(e)
    PAGES["/running"] = (401, {})
    try:
        models.poll_once(url, {}); assert False
    except RuntimeError as e:
        assert "ARGOS_API_KEY" in str(e)
    srv.shutdown()


def test_fresh_is_empty_when_off_or_stale(monkeypatch):
    with models._lock:
        models._state.update(enabled=True, ok=True, ts=1, busy=True, idle=False, inflight=1)
    assert models.fresh() == {}                       # ts far in the past
    import time
    with models._lock:
        models._state.update(ts=time.time())
    assert models.fresh()["busy"] is True
    with models._lock:
        models._state.update(enabled=False)
    assert models.fresh() == {}


STATUS = {"ok": True, "connected": True, "pool": True,
          "models": [{"id": "gemma", "state": "ready", "cards": ["0"], "apps": ["FAITH"], "busy": 1},
                     {"id": "whisper", "state": "ready", "cards": ["2"], "apps": [], "busy": 0},
                     {"id": "big", "state": "ready", "cards": ["pc2:0"], "apps": ["titan"], "busy": 1}],
          "requests": [{"model": "gemma", "app": "FAITH"}, {"model": "big", "app": "titan"}],
          "queue": [], "loading": []}


def test_schedule_status_counts_only_these_cards():
    f = models.summarize_status(STATUS, {"argos_cards": "0=card1, 1=card2"})
    assert [m["model"] for m in f["models"]] == ["gemma"] and f["inflight"] == 1 and f["apps"] == ["FAITH"]
    assert f["busy"] and not f["idle"]
    assert f["per_card"] == {"card1": [{"model": "gemma", "state": "ready", "apps": ["FAITH"], "busy": 1}]}
    # no map: every local card counts (whisper on card 2 too), the GPU node's card never does
    f = models.summarize_status(STATUS, {})
    assert sorted(m["model"] for m in f["models"]) == ["gemma", "whisper"] and f["inflight"] == 1


def test_schedule_status_loading_and_queue_are_heat_coming():
    st = {**STATUS, "models": [{"id": "coder", "state": "starting", "cards": ["1"]}], "requests": [],
          "loading": [{"model": "coder", "unloading": [], "waiting": 2, "seconds": 3}],
          "queue": [{"model": "coder", "position": 1}]}
    f = models.summarize_status(st, {"argos_cards": "0,1"})
    assert f["busy"] and f["loading"] == ["coder"] and f["queued"] == 1
    f = models.summarize_status({**STATUS, "models": [], "requests": []}, {"argos_cards": "0,1"})
    assert f["idle"] and not f["busy"]


def test_schedule_status_without_pool_uses_model_names():
    st = {"connected": True, "pool": False, "models": [{"id": "gemma", "state": "ready"}, {"id": "p4-whisper", "state": "ready"}],
          "requests": [{"model": "p4-whisper", "app": "omi"}], "queue": [], "loading": []}
    f = models.summarize_status(st, {"argos_models": "gemma"})
    assert [m["model"] for m in f["models"]] == ["gemma"] and not f["busy"] and not f["idle"]


def test_poll_prefers_schedule_status_and_reports_a_down_engine(monkeypatch):
    monkeypatch.setattr(models, "API_KEY", "")
    srv, url = serve()
    PAGES.clear()
    PAGES["/api/schedule/status"] = (200, STATUS)
    assert models.poll_once(url, {"argos_cards": "0"})["source"] == "schedule"
    PAGES["/api/schedule/status"] = (200, {"connected": False, "error": "the engine is not running", "models": []})
    try:
        models.poll_once(url, {}); assert False
    except RuntimeError as e:
        assert "engine" in str(e)
    PAGES["/api/schedule/status"] = (403, {})
    try:
        models.poll_once(url, {}); assert False
    except RuntimeError as e:
        assert "read" in str(e)
    srv.shutdown()
