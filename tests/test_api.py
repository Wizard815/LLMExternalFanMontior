"""The web API: a bad body is a 400, and /api/state carries the server clock."""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("SETTINGS_PATH", os.path.join(tempfile.mkdtemp(), "settings.json"))
os.environ["FAN_BRIDGE_NO_LOOP"] = "1"

import app as fan_app  # noqa: E402


def test_a_preset_call_with_a_body_that_is_not_an_object_is_a_400_not_a_crash():
    c = fan_app.app.test_client()
    old, fan_app.TOKEN = fan_app.TOKEN, ""
    try:
        r = c.post("/api/presets/apply", json=["Quiet"])
        assert r.status_code == 400 and "no preset" in r.get_json()["error"]
    finally:
        fan_app.TOKEN = old


def test_state_carries_the_server_clock_for_the_dashboard():
    import time
    j = fan_app.app.test_client().get("/api/state").get_json()
    assert abs(j["now"] - time.time()) < 5
