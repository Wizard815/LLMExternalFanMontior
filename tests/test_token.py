"""FAN_BRIDGE_TOKEN: writes need X-Fan-Token once it is set; reads stay open."""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("SETTINGS_PATH", os.path.join(tempfile.mkdtemp(), "settings.json"))
os.environ["FAN_BRIDGE_NO_LOOP"] = "1"

import app as fan_app  # noqa: E402
import power           # noqa: E402


def client(monkeypatch, token="", power_token=""):
    monkeypatch.setattr(fan_app, "TOKEN", token)
    monkeypatch.setattr(power, "TOKEN", power_token)
    return fan_app.app.test_client()


def test_no_token_set_keeps_writes_open(monkeypatch):
    c = client(monkeypatch)
    assert c.post("/api/settings", json={"load_floor_pct": 40}).status_code == 200


def test_writes_are_refused_without_the_token(monkeypatch):
    c = client(monkeypatch, token="s3cret")
    for path, body in (("/api/settings", {"jbod_host": "evil.example"}), ("/api/presets/apply", {"name": "Quiet"}),
                       ("/api/jbod/selftest", {}), ("/api/power", {"cards": {}})):
        r = c.post(path, json=body)
        assert r.status_code == 401 and r.get_json()["token"] is True, path
        assert c.post(path, json=body, headers={"X-Fan-Token": "wrong"}).status_code == 401, path
    assert fan_app.config.load()["jbod_host"] != "evil.example"


def test_reads_stay_open_and_the_token_lets_writes_through(monkeypatch):
    c = client(monkeypatch, token="s3cret")
    assert c.get("/api/state").status_code == 200
    assert c.get("/api/power").status_code == 200
    r = c.post("/api/settings", json={"busy_floor_pct": 45}, headers={"X-Fan-Token": "s3cret"})
    assert r.status_code == 200 and r.get_json()["settings"]["busy_floor_pct"] == 45


def test_power_token_still_opens_power_only(monkeypatch):
    c = client(monkeypatch, token="s3cret", power_token="pw")
    assert c.post("/api/power", json={"cards": {}}, headers={"X-Power-Token": "pw"}).status_code == 200
    assert c.post("/api/settings", json={"load_floor_pct": 40}, headers={"X-Power-Token": "pw"}).status_code == 401
    # the main token works for power too
    assert c.post("/api/power", json={"cards": {}}, headers={"X-Fan-Token": "s3cret"}).status_code == 200


def test_power_token_alone_behaves_as_before(monkeypatch):
    c = client(monkeypatch, power_token="pw")
    assert c.post("/api/power", json={"cards": {}}).status_code == 403
    assert c.post("/api/power", json={"cards": {}}, headers={"X-Power-Token": "pw"}).status_code == 200


def test_writes_another_site_starts_are_refused(monkeypatch):
    c = client(monkeypatch)  # no token: the case a page on another site could use
    evil = {"Sec-Fetch-Site": "cross-site", "Origin": "https://evil.example"}
    for path, body in (("/api/settings", {"jbod_host": "evil.example"}), ("/api/jbod/selftest", {}),
                       ("/api/power", {"cards": {}})):
        assert c.post(path, json=body, headers=evil).status_code == 403, path
        assert c.post(path, json=body, headers={"Sec-Fetch-Site": "same-site"}).status_code == 403, path
        assert c.post(path, json=body, headers={"Origin": "https://evil.example"}).status_code == 403, path
    assert fan_app.config.load()["jbod_host"] != "evil.example"
    ok = c.post("/api/settings", json={"load_floor_pct": 41}, headers={"Sec-Fetch-Site": "same-origin"})
    assert ok.status_code == 200, "the dashboard itself"
    assert c.post("/api/settings", json={"load_floor_pct": 42}, headers={"Origin": "http://localhost"}).status_code == 200
    assert c.post("/api/settings", json={"load_floor_pct": 43}).status_code == 200, "Argos and scripts"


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
