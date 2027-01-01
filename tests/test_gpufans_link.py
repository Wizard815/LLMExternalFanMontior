"""gpufans.py: the link to the ESP32 when it misbehaves (fake senders, no hardware)."""
import os
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("SETTINGS_PATH", os.path.join(tempfile.mkdtemp(), "settings.json"))

import config   # noqa: E402
import gpufans  # noqa: E402


def test_a_garbled_http_answer_is_a_failed_send_not_a_dead_sender(monkeypatch):
    import http.client
    s = {**config.DEFAULTS, "gpu_fans_host": "esp-gpu.local", "gpu_fans_ttl_sec": 5}
    monkeypatch.setattr(config, "load", lambda: dict(s))
    answers = [http.client.IncompleteRead(b"{"), http.client.BadStatusLine("x"), ["not", "an", "object"]]
    sent = []

    def sender(host, pct, ttl, fs, temp=None, fans=None):
        sent.append(pct)
        a = answers.pop(0) if answers else {"pct": 40}
        if isinstance(a, Exception):
            raise a
        return a

    g = gpufans.GpuFans(sender)
    died = []

    def run():
        try:
            g.run()
        except Exception as e:      # what loop._supervise would catch and restart
            died.append(e)

    threading.Thread(target=run, daemon=True).start()
    for want_fails in (1, 2, 3):
        g.request(40)
        assert not g.results.get(timeout=3)["ok"]
        assert g.fails == want_fails and g.error
    assert not died and not g.link_ok()          # three in a row: the tiers are dropped
    g.request(40)
    assert g.results.get(timeout=3)["ok"] and g.link_ok()


def test_a_half_written_command_closes_the_port(monkeypatch):
    import pty
    master, slave = pty.openpty()
    link = gpufans.SerialLink("/dev/gpu-fans", opener=lambda path: os.dup(slave))
    real = os.write
    monkeypatch.setattr(gpufans.os, "write", lambda fd, data: real(fd, data[:5]))
    try:
        link.command("SET pct=50", timeout=0.3)
        assert False
    except OSError as e:
        assert "part of the command" in str(e)
    assert link.fd is None


def test_a_port_no_longer_in_use_is_let_go(monkeypatch):
    class Link:
        def __init__(self, host):
            self.host, self.open = host, True

        def command(self, line, timeout):
            return {"pct": 1}

        def close(self):
            self.open = False

    monkeypatch.setattr(gpufans, "SerialLink", Link)
    monkeypatch.setattr(gpufans, "_links", {})
    gpufans.send("/dev/old", 30, 15, 100)
    old = gpufans._links["/dev/old"]
    gpufans.send("/dev/new", 30, 15, 100)
    assert not old.open and list(gpufans._links) == ["/dev/new"]
    new = gpufans._links["/dev/new"]
    # blanking gpu_fans_host (the bench test asks for it) frees the port too
    s = {**config.DEFAULTS, "gpu_fans_host": ""}
    monkeypatch.setattr(config, "load", lambda: dict(s))
    g = gpufans.GpuFans()
    threading.Thread(target=g.run, daemon=True).start()
    g.request(30)
    for _ in range(30):
        if not new.open:
            break
        time.sleep(0.1)
    assert not new.open and not gpufans._links


def test_keep_alive_stops_when_the_control_loop_goes_silent(monkeypatch):
    s = {**config.DEFAULTS, "gpu_fans_host": "fake", "gpu_fans_ttl_sec": 1.0}
    monkeypatch.setattr(config, "load", lambda: dict(s))
    sent = []
    g = gpufans.GpuFans(lambda *a, **kw: sent.append(a) or {})
    threading.Thread(target=g.run, daemon=True).start()
    g.request(30, temp=50.0)
    time.sleep(2.5)            # the loop is stuck: no request() or heat()
    n = len(sent)
    time.sleep(1.5)
    assert n >= 1 and len(sent) == n      # quiet, so the ESP32's own failsafe runs
    g.heat(60.0)               # the loop is back
    time.sleep(1.5)
    assert len(sent) > n and sent[-1][4] == 60.0
