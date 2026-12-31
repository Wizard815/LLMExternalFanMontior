"""gpufans.py: GPU fans on an ESP32 for the fan tiers (fake sender, no network)."""
import pathlib
import os
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("SETTINGS_PATH", os.path.join(tempfile.mkdtemp(), "settings.json"))

import config   # noqa: E402
import gpufans  # noqa: E402


def test_sends_min_ttl_and_failsafe_then_drops_the_link_after_three_failures():
    config.save({"gpu_fans_host": "esp-gpu.local", "gpu_fans_min_pct": 25, "gpu_fans_failsafe_pct": 100,
                 "gpu_fans_ttl_sec": 5})
    calls, down = [], {"v": False}

    def sender(host, pct, ttl, fs, temp=None, fans=None):
        if down["v"]:
            raise OSError("no route")
        calls.append((host, pct, ttl, fs))
        return {"pct": pct}

    g = gpufans.GpuFans(sender)
    threading.Thread(target=g.run, daemon=True).start()
    g.request(10, None, 70.0)
    r = g.results.get(timeout=3)
    assert r["ok"] and r["pct"] == 10
    assert calls[-1] == ("esp-gpu.local", [25, 25, 25], 5, 100)   # never below the minimum
    assert g.link_ok() and g.snapshot()["sent_pct"] == 10
    down["v"] = True
    for _ in range(3):
        g.request(80)
        time.sleep(1.2)
    assert not g.link_ok() and "no route" in g.snapshot()["error"]
    while not g.results.empty():
        assert not g.results.get_nowait()["ok"]                 # each failed change is reported
    down["v"] = False
    g.request(80)
    assert g.results.get(timeout=3)["ok"] and g.link_ok()


def test_not_configured_means_no_tiers():
    assert not gpufans.GpuFans().configured({"gpu_fans_host": " "})
    assert gpufans.GpuFans().configured({"gpu_fans_host": "10.0.0.9"})


def test_card_map():
    m = gpufans.card_map({"gpu_fans_cards": "0000:88:00.0=1, 0000:B1:00.0=2; bad, 0000:01:00.0=9"})
    assert m == {"0000:88:00.0": 0, "0000:b1:00.0": 1}
    assert gpufans.card_map({"gpu_fans_cards": ""}) == {}


def test_send_carries_per_fan_speeds_and_the_highest_for_old_firmware(monkeypatch):
    seen = {}

    class Resp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return b'{"pct": 70}'

    def fake_open(req, timeout):
        seen["url"], seen["token"] = req.full_url, req.headers.get("X-token")
        return Resp()

    monkeypatch.setattr(gpufans.urllib.request, "urlopen", fake_open)
    monkeypatch.setattr(gpufans, "TOKEN", "t0k")
    assert gpufans.send("esp", [40, 70, 25], 15, 100, 81.24) == {"pct": 70}
    assert "pct=70" in seen["url"] and "pcts=40%2C70%2C25" in seen["url"] and "t=81.2" in seen["url"]
    assert seen["token"] == "t0k"
    gpufans.send("esp", 55, 15, 100)
    assert "pct=55" in seen["url"] and "pcts" not in seen["url"]


def test_each_card_follows_its_own_curve():
    import loop
    s = {**config.load(), "thresholds": [[60, 20], [70, 40], [78, 60], [84, 80], [90, 100], [96, 100]],
         "gpu_fans_min_pct": 25, "predict_sec": 0, "hold_sec": 30, "step_down_sec": 10, "step_down_pct": 10}
    cmap = {"0000:88:00.0": 0, "0000:b1:00.0": 1}
    gpus = [{"card": "card1", "pci": "0000:88:00.0", "fan_curve_c": 88.0, "memory_c": 60.0},
            {"card": "card2", "pci": "0000:b1:00.0", "fan_curve_c": 65.0, "memory_c": 55.0}]
    pc = loop.PerCardFans()
    pcts, per = pc.decide(gpus, cmap, 95, 0, {**s, "mem_offset_c": None})
    assert pcts[0] == 95 and pcts[1] == 30 and pcts[2] == 95     # own curves; ch3 unmapped -> hottest
    assert [p["pct"] for p in per] == [95, 30]
    pc.commit(cmap, pcts)
    gpus[0]["fan_curve_c"] = 70.0                                  # card1 cools: holds, then steps down
    assert pc.decide(gpus, cmap, 40, 5, {**s, "mem_offset_c": None})[0][0] == 95
    assert pc.decide(gpus, cmap, 40, 36, {**s, "mem_offset_c": None})[0][0] == 85
    gpus[1] = {**gpus[1], "fan_curve_c": None, "memory_c": None}  # card2's sensor gone -> hottest card's speed
    assert pc.decide(gpus, cmap, 40, 37, {**s, "mem_offset_c": None})[0][1] == 40
    assert pc.decide(gpus, cmap, 60, 38, {**s, "mem_offset_c": None}, failsafe=True)[0] == [60, 60, 60]


def _fake_esp(master, replies):
    """Read lines from the pty's master end and answer like firmware 1.4.0."""
    buf = b""
    while True:
        try:
            chunk = os.read(master, 1024)
        except OSError:
            return
        if not chunk:
            return
        buf += chunk
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            replies.append(line.decode().rstrip("\r"))
            os.write(master, b"booting...\r\n{\"fw\":\"1.4.0\",\"link\":\"usb\",\"pct\":70}\r\n"
                     if line.startswith(b"SET") else b"{\"error\":\"unknown command\"}\n")


def test_usb_serial_link_writes_set_lines_and_skips_debug_text():
    import pty
    import tty
    master, slave = pty.openpty()
    tty.setraw(slave)      # no echo back to the fake ESP32, as the real port is set up
    seen = []
    threading.Thread(target=_fake_esp, args=(master, seen), daemon=True).start()
    link = gpufans.SerialLink("serial:/dev/fake", opener=lambda path: os.dup(slave))
    out = link.command(gpufans.serial_line([40, 70, 25], 15, 100, 81.24))
    assert out["link"] == "usb" and out["pct"] == 70
    assert seen[-1] == "SET pct=70 pcts=40,70,25 ttl=15 fs=100 t=81.2"
    try:
        link.command("BOGUS")
        assert False, "error reply should raise"
    except ValueError as e:
        assert "unknown command" in str(e)
    assert gpufans.serial_line(55, 15, 100) == "SET pct=55 ttl=15 fs=100"
    assert gpufans.is_serial("/dev/gpu-fans") and not gpufans.is_serial("10.0.0.9")


def test_usb_serial_link_times_out_and_reopens():
    import pty
    master, slave = pty.openpty()
    opened = []

    def opener(path):
        opened.append(path)
        return os.dup(slave)

    link = gpufans.SerialLink("/dev/gpu-fans", opener=opener)
    try:
        link.command("SET pct=50", timeout=0.3)    # nobody answers
        assert False
    except OSError as e:
        assert "no answer" in str(e)
    assert link.fd is None                          # closed, so the next send reopens
    seen = []
    threading.Thread(target=_fake_esp, args=(master, seen), daemon=True).start()
    assert link.command("SET pct=50")["pct"] == 70
    assert opened == ["/dev/gpu-fans", "/dev/gpu-fans"]


def test_one_fan_wired_sends_zero_to_empty_channels_so_they_never_read_as_stalled():
    s = {**config.load(), "gpu_fans_min_pct": 25, "gpu_fans_fitted": "1",
         "gpu_fans_cards": "0000:88:00.0=1, 0000:b1:00.0=2"}
    assert gpufans.fitted(s) == {0}
    assert gpufans.wire_pcts([10, 80, 80], s) == [25, 0, 0]       # firmware: 0 -> 20 %, below its 25 % stall check
    assert gpufans.fitted_map(s) == {"0000:88:00.0": 0}            # card2's channel is empty: no fan of its own
    assert gpufans.fitted({"gpu_fans_fitted": ""}) == {0, 1, 2}    # empty or junk = all three
    assert gpufans.fitted({"gpu_fans_fitted": "9, x"}) == {0, 1, 2}
    assert gpufans.wire_pcts([10, 80, 30], {**s, "gpu_fans_fitted": "1,2,3"}) == [25, 80, 30]
    assert gpufans.fans_arg(s) == "1" and gpufans.fans_arg({"gpu_fans_fitted": "2,1"}) == "1,2"
    assert gpufans.serial_line([25, 0, 0], 15, 100, fans="1").endswith("fans=1")   # firmware 1.5.0 keeps it


def test_card_without_a_fan_makes_ilo_follow_its_curve():
    import loop
    s = {**config.load(), "thresholds": [[60, 20], [70, 40], [78, 60], [84, 80], [90, 100], [96, 100]],
         "gpu_fans_min_pct": 25, "predict_sec": 0, "hold_sec": 30, "step_down_sec": 10, "step_down_pct": 10,
         "min_fan_pct": 0, "mem_offset_c": None}
    gpus = [{"card": "card1", "pci": "0000:88:00.0", "fan_curve_c": 70.0, "memory_c": 60.0},
            {"card": "card2", "pci": "0000:b1:00.0", "fan_curve_c": 84.0, "memory_c": 60.0}]
    pc = loop.PerCardFans()
    pct, st = pc.unfanned(gpus, {"0000:88:00.0": 0}, 90, 0, s)
    assert pct == 80 and st["card"] == "card2" and st["temp"] == 84.0
    gpus[1]["fan_curve_c"] = 65.0                                   # cools: holds, then steps down
    assert pc.unfanned(gpus, {"0000:88:00.0": 0}, 40, 5, s)[0] == 80
    assert pc.unfanned(gpus, {"0000:88:00.0": 0}, 40, 36, s)[0] == 70
    assert pc.unfanned(gpus, {"0000:88:00.0": 0}, 60, 37, s, failsafe=True)[0] == 60
    both = {"0000:88:00.0": 0, "0000:b1:00.0": 1}
    assert pc.unfanned(gpus, both, 60, 38, s) == (None, None)      # every card has a fan
    assert pc.unfanned(gpus, {}, 60, 38, s) == (None, None)        # no map: nothing to tell apart


def test_a_stalled_fitted_fan_drops_the_tiers_until_it_turns_again(monkeypatch):
    stalled = [True, False, False]
    s = dict(gpufans.DEFAULTS, gpu_fans_host="x", gpu_fans_fitted="1", gpu_fans_ttl_sec=5)
    monkeypatch.setattr(config, "load", lambda: s)
    g = gpufans.GpuFans(sender=lambda *a, **k: {"fw": "t", "stalled": list(stalled)})
    threading.Thread(target=g.run, daemon=True).start()
    g.request(40)
    g.results.get(timeout=2)
    assert not g.link_ok() and g.snapshot()["error"] == "fan 1 stalled"
    stalled[0] = False
    g.request(45)
    g.results.get(timeout=2)
    assert g.link_ok() and g.snapshot()["error"] is None


def test_a_rising_temperature_is_resent_while_the_speed_stays(monkeypatch):
    temps = []
    s = dict(gpufans.DEFAULTS, gpu_fans_host="x", gpu_fans_fitted="1", gpu_fans_ttl_sec=60)
    monkeypatch.setattr(config, "load", lambda: s)
    g = gpufans.GpuFans(sender=lambda host, pcts, ttl, fs, temp=None, **k: temps.append(temp) or {"fw": "t"})
    threading.Thread(target=g.run, daemon=True).start()
    g.request(100, temp=70.0)
    g.results.get(timeout=2)
    g.heat(83.0)
    for _ in range(100):
        if temps[-1] == 83.0:
            break
        time.sleep(0.02)
    assert temps == [70.0, 83.0]


def test_manual_speed_gives_way_to_a_hot_or_unread_card():
    s = {**gpufans.DEFAULTS, "gpu_fans_mode": "manual", "gpu_fans_manual_pct": 10}
    assert gpufans.manual_pct({**s, "gpu_fans_mode": "auto"}, 50, 60) is None
    assert gpufans.manual_pct(s, 50, 60) == 10
    assert gpufans.manual_pct(s, 82, 60) == 60
    assert gpufans.manual_pct(s, None, 60) == 60
    assert gpufans.wire_pcts([10, 0, 0], {**s, "gpu_fans_fitted": "1"}) == [10, 0, 0]


def test_fan2_temperatures_are_kept_in_order():
    saved = config.save({"gpu_fan2_on_c": 60, "gpu_fan2_max_c": 85, "gpu_fan2_off_c": 80, "gpu_fans_hot_c": 60})
    assert (saved["gpu_fan2_off_c"], saved["gpu_fan2_max_c"], saved["gpu_fan2_on_c"], saved["gpu_fans_hot_c"]) \
        == (59, 60, 60, 61)


def test_one_click_setup_is_accepted_as_written():
    import importlib.util
    path = pathlib.Path(__file__).resolve().parent.parent / "tools" / "setup_duo.py"
    spec = importlib.util.spec_from_file_location("setup_duo", path)
    duo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(duo)
    saved = config.save({**duo.SETTINGS, "gpu_fans_host": "/hostdev/serial/by-id/usb-x"})
    assert {k: saved[k] for k in duo.SETTINGS} == duo.SETTINGS


def test_every_setting_on_the_dashboard_exists():
    import re
    page = (pathlib.Path(__file__).resolve().parent.parent / "static" / "index.html").read_text()
    keys = set(re.findall(r"\['([a-z][a-z0-9_]+)', '[^']*', '(?:%|s|W|temp|dT|text|bool|curve|select:[^']*|)'\]", page))
    known = set(config.SCHEMA) | set(config.CURVE_KEYS) | set(config.SPECIAL_KEYS)
    assert {"gpu_fans_mode", "gpu_fan2_mode", "assist_floor_pct"} <= keys
    assert not keys - known


def test_the_containers_view_of_a_usb_port_is_serial_not_a_web_address():
    for host in ("/dev/ttyUSB0", "/hostdev/serial/by-id/usb-1a86", "serial:/hostdev/ttyUSB0"):
        assert gpufans.is_serial(host)
    assert not gpufans.is_serial("192.0.2.5")


def test_a_port_saved_while_the_sender_waits_does_not_lose_the_first_speed():
    sent = []
    config.save({"gpu_fans_host": ""})
    fans = gpufans.GpuFans(lambda host, pct, *a, **k: sent.append(host) or {"stalled": []})
    threading.Thread(target=fans.run, daemon=True).start()
    time.sleep(0.3)                          # waiting, with no port yet
    config.save({"gpu_fans_host": "192.0.2.7"})
    fans.request(60, temp=50)
    for _ in range(50):
        if sent:
            break
        time.sleep(0.05)
    config.save({"gpu_fans_host": ""})
    assert sent[:1] == ["192.0.2.7"]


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
