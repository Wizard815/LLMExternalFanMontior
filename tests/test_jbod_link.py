"""JBOD link: drives that can't be read, and a garbled ESP32 answer."""
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("SETTINGS_PATH", os.path.join(tempfile.mkdtemp(), "settings.json"))

import config  # noqa: E402
import jbod  # noqa: E402
from test_jbod import S  # noqa: E402


def test_smartctl_that_cannot_open_the_disk_is_unreadable_not_asleep(monkeypatch):
    import json
    import subprocess
    import pytest

    def fake(out, rc):
        return lambda *a, **kw: subprocess.CompletedProcess(a, rc, stdout=json.dumps(out), stderr="")

    opened = {"smartctl": {"exit_status": 2, "messages": [
        {"string": "Smartctl open device: /dev/sdb failed: No such device", "severity": "error"}]}}
    monkeypatch.setattr(jbod.subprocess, "run", fake(opened, 2))
    assert jbod._smartctl("sdb") == (None, False)
    monkeypatch.setattr(jbod.subprocess, "run", fake({"smartctl": {"exit_status": 2}}, 2))
    assert jbod._smartctl("sdb") == (None, True)            # really asleep
    monkeypatch.setattr(jbod.subprocess, "run", fake({"temperature": {"current": 41}}, 0))
    assert jbod._smartctl("sdb") == (41.0, False)

    # No drive readable and not all asleep: "unreadable" (failsafe), never "all spun down" (minimum).
    blind = [{"name": "sdb", "device": "sdb", "temp_c": None, "standby": False, "used": True},
             {"name": "sdc", "device": "sdc", "temp_c": None, "standby": True, "used": True}]
    with pytest.raises(RuntimeError, match="no temperature from sdb"):
        jbod.check_readable(blind)
    jbod.check_readable([{**d, "standby": True} for d in blind])          # all asleep: fine
    jbod.check_readable(blind + [{"name": "sdd", "device": "sdd", "temp_c": 38.0, "standby": False, "used": True}])
    jbod.check_readable([{**blind[0], "used": False}])                    # not a JBOD drive


def test_a_garbled_answer_from_the_esp32_does_not_end_the_jbod_thread(monkeypatch):
    import http.client
    s = S(jbod_enabled=True, jbod_poll_sec=2)
    monkeypatch.setattr(config, "load", lambda: dict(s))
    monkeypatch.setattr(jbod, "read_drives", lambda s, cache, now: [])
    answers = [http.client.IncompleteRead(b"{"), ["a list"], {"pct": 25, "rpm": [900, None, "x"]}]

    class Stop(Exception):
        pass

    def send(*a, **kw):
        if not answers:
            raise Stop()
        a = answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a

    monkeypatch.setattr(jbod, "send", send)
    monkeypatch.setattr(jbod.time, "sleep", lambda sec: None)
    logs = []
    try:
        jbod.run_forever(logs.append)
    except Stop:
        pass
    assert not answers and jbod.state["esp_ok"]       # it got through all three
    assert any("can't reach" in l for l in logs) and any("reachable again" in l for l in logs)
