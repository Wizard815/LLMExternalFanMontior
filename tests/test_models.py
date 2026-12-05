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
    f = models.poll_once(url, [])
    assert f["busy"] and f["inflight"] == 1 and f["models"] == [{"model": "gemma4", "state": "ready"}]
    assert ("/running", "Bearer k1") in SEEN
    srv.shutdown()


def test_llama_swap_without_inflight_and_wrong_url(monkeypatch):
    monkeypatch.setattr(models, "API_KEY", "")
    srv, url = serve()
    PAGES.clear()
    PAGES["/running"] = (200, {"running": []})
    f = models.poll_once(url, [])
    assert f["idle"] and f["has_inflight_api"] is False
    PAGES.clear()
    try:
        models.poll_once(url, []); assert False
    except RuntimeError as e:
        assert "argos_url" in str(e)
    PAGES["/running"] = (401, {})
    try:
        models.poll_once(url, []); assert False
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
