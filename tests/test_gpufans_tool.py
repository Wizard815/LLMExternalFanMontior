"""tools/gpufans_test.py: the one-fan bench test, against a fake ESP32 (no hardware)."""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("SETTINGS_PATH", os.path.join(tempfile.mkdtemp(), "settings.json"))

import importlib.util  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "gpufans_test", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools", "gpufans_test.py"))
gpufans_test = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gpufans_test)


class FakeEsp:
    """Answers like firmware 1.4.0 with fan 1 wired: rpm follows its %, empty channels read 0."""

    def __init__(self, clock, wired=(0,), pwm_ok=True, fw="1.5.0"):
        self.clock, self.wired, self.pwm_ok, self.fw = clock, wired, pwm_ok, fw
        self.stored = [True, True, True]
        self.pcts, self.cmd_at, self.ttl, self.sent = [100, 100, 100], None, 15, []

    def rpm(self, i, pct):
        return (pct * 30 if self.pwm_ok else 2000) if i in self.wired else 0

    def command(self, line):
        self.sent.append(line)
        fresh = self.cmd_at is not None and self.clock.t - self.cmd_at < self.ttl
        if line.startswith("FANS"):
            self.stored = [str(i + 1) in line.split()[1] for i in range(3)]
        if line.startswith("SET"):
            kv = dict(p.split("=") for p in line.split()[1:])
            self.pcts = [max(20, int(x)) for x in kv["pcts"].split(",")]
            self.ttl, self.cmd_at, fresh = int(kv["ttl"]), self.clock.t, True
        pcts = self.pcts if fresh else [100, 100, 100]
        rpm = [self.rpm(i, p) for i, p in enumerate(pcts)]
        st = {"fw": self.fw, "wired": self.stored, "link": "usb", "mode": "server" if fresh else "failsafe", "pcts": pcts, "rpm": rpm,
              "failsafe_pct": 100, "stalled": [p >= 25 and r < 150 for p, r in zip(pcts, rpm)]}
        if line == "STATUS" and self.sent.count("SELFTEST"):
            st["selftest"] = {"state": "done", "fans": [
                {"rpm30": self.rpm(i, 30), "rpm60": self.rpm(i, 60), "rpm100": self.rpm(i, 100),
                 "alone": self.rpm(i, 100),
                 "verdict": "ok" if i in self.wired and self.pwm_ok else "speed ignores PWM" if i in self.wired
                 else "no tach signal"} for i in range(3)]}
        return json.loads(json.dumps(st))

    def close(self):
        pass


class Clock:
    def __init__(self):
        self.t = 0.0

    def time(self):
        return self.t

    def sleep(self, s):
        self.t += s


def test_one_fan_passes_and_empty_channels_never_stall(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(gpufans_test, "time", clock)
    esp = FakeEsp(clock)
    assert gpufans_test.main(["/dev/fake", "--fans", "1"], link=esp) == 0
    sets = [s for s in esp.sent if s.startswith("SET")]
    assert "FANS 1" in esp.sent and esp.stored == [True, False, False]
    assert sets and all(s.endswith("fans=1") for s in sets)
    assert sets and all(" pcts=" in s and s.split("pcts=")[1].split()[0].endswith(",0,0") for s in sets)


def test_a_fan_that_ignores_pwm_fails(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(gpufans_test, "time", clock)
    assert gpufans_test.main(["/dev/fake"], link=FakeEsp(clock, pwm_ok=False)) == 1


def test_firmware_140_still_passes_without_fans_key(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(gpufans_test, "time", clock)
    esp = FakeEsp(clock, fw="1.4.0")
    assert gpufans_test.main(["/dev/fake"], link=esp) == 0
    assert not any(s.startswith("FANS") for s in esp.sent)


def test_the_two_fan_firmware_is_told_apart_not_a_crash(monkeypatch, capsys):
    clock = Clock()
    monkeypatch.setattr(gpufans_test.time, "time", clock.time)
    monkeypatch.setattr(gpufans_test.time, "sleep", clock.sleep)
    esp = FakeEsp(clock, fw="mi50-duo-2.0")
    assert gpufans_test.main(["/dev/fake"], link=esp) == 2
    assert "mi50-duo" in capsys.readouterr().out and esp.sent == ["STATUS"]
