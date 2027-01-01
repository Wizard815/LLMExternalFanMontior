"""run_forever end to end, against fake sensors and a fake clock: the pieces
are unit-tested elsewhere, this checks that they are wired together."""
import os
import sys
import tempfile
import threading
import time as real_time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("SETTINGS_PATH", os.path.join(tempfile.mkdtemp(), "settings.json"))

import config  # noqa: E402
import ilo_fan  # noqa: E402
import loop  # noqa: E402
import models  # noqa: E402

A = {"pci": "0000:88:00.0", "card": "card1", "fan_curve_c": 50.0, "junction_c": 50.0, "memory_c": 45.0,
     "fan_curve_kind": "junction", "power_w": 20.0, "busy_pct": 0.0}
B = {**A, "pci": "0000:b1:00.0", "card": "card3"}


class Stop(BaseException):
    pass


class FakeTime:
    """Stands in for the time module inside loop.py: sleep() moves the clock."""

    def __init__(self, cycles):
        self.now, self.left = 1_800_000_000.0, cycles

    def time(self):
        return self.now

    def sleep(self, sec):
        if threading.current_thread() is not threading.main_thread():
            real_time.sleep(0.001)  # a helper thread backing off
            return
        self.left -= 1
        if self.left <= 0:
            raise Stop
        self.now += sec
        real_time.sleep(0.003)      # let the writer thread answer

    strftime = staticmethod(real_time.strftime)
    monotonic = staticmethod(real_time.monotonic)


def run(monkeypatch, script, settings=None, cycles=60):
    """script(cycle) -> the GPU list for that poll. Returns the state history."""
    s = {**config.DEFAULTS, "evidence_enabled": False, "heat_enabled": False, **(settings or {})}
    seen, n = [], [0]

    def sensors():
        n[0] += 1
        seen.append(dict(loop.state))
        return [dict(g) for g in script(n[0])]

    monkeypatch.setattr(config, "load", lambda: dict(s))
    monkeypatch.setattr(ilo_fan, "get_gpu_sensors", sensors)
    monkeypatch.setattr(models, "fresh", lambda: {})
    monkeypatch.setattr(loop, "gpu_procs", lambda: set())
    monkeypatch.setattr(loop, "time", FakeTime(cycles))
    with pytest.raises(Stop):
        loop.run_forever(None)
    seen.append(dict(loop.state))
    return seen


def test_cool_cards_leave_the_fans_to_ilo(monkeypatch):
    seen = run(monkeypatch, lambda i: [A, B])
    assert seen[-1]["phase"] == "ilo" and seen[-1]["control_c"] == 56.0      # HBM 45 + mem_offset_c 11
    assert seen[-1]["last_error"] is None and len(seen[-1]["gpus"]) == 2


def test_a_hot_card_raises_the_minimum_to_the_curve(monkeypatch):
    hot = {**A, "fan_curve_c": 90.0, "junction_c": 90.0}
    seen = run(monkeypatch, lambda i: [hot, B])
    assert seen[-1]["floor_pct"] == 70 and seen[-1]["phase"] in ("raise", "steady")


def test_one_card_going_quiet_sets_the_failsafe_and_its_return_clears_it(monkeypatch):
    seen = run(monkeypatch, lambda i: [A, B] if i < 10 or i >= 40 else [A], cycles=80)
    mid = seen[35]
    assert mid["phase"] == "failsafe" and "card3" in mid["last_error"]
    assert mid["floor_pct"] == config.DEFAULTS["failsafe_fan_pct"]
    assert seen[-1]["phase"] != "failsafe" and seen[-1]["last_error"] is None
    assert any("All cards are readable again" in line for line in seen[-1]["recent_log"])


def test_no_sensors_at_all_sets_the_failsafe(monkeypatch):
    seen = run(monkeypatch, lambda i: [A, B] if i < 5 else [])
    assert seen[-1]["phase"] == "failsafe" and seen[-1]["floor_pct"] == config.DEFAULTS["failsafe_fan_pct"]


def test_a_restarted_loop_keeps_its_helper_threads(monkeypatch):
    run(monkeypatch, lambda i: [A, B], cycles=5)
    first = dict(loop._workers)
    before = threading.active_count()
    run(monkeypatch, lambda i: [A, B], cycles=5)
    assert loop._workers == first and threading.active_count() == before


def test_a_dead_ilo_is_logged_once_a_minute_not_every_retry(monkeypatch):
    class DeadIlo:
        def read_status(self):
            raise OSError("down")

        def set_fan_floor_pct(self, pct):
            return False

    loop._workers.clear()
    hot = {**A, "fan_curve_c": 90.0, "junction_c": 90.0}
    monkeypatch.setattr(loop, "PUSH_RETRY_SEC", 0)        # every poll is a retry
    s = {**config.DEFAULTS, "evidence_enabled": False, "heat_enabled": False}
    monkeypatch.setattr(config, "load", lambda: dict(s))
    monkeypatch.setattr(ilo_fan, "get_gpu_sensors", lambda: [dict(hot), dict(B)])
    monkeypatch.setattr(models, "fresh", lambda: {})
    monkeypatch.setattr(loop, "gpu_procs", lambda: set())
    monkeypatch.setattr(loop, "time", FakeTime(300))      # 30 s of polls
    with loop._lock:
        loop.state["recent_log"].clear()
    with pytest.raises(Stop):
        loop.run_forever(DeadIlo())
    loop._workers.clear()
    lines = [x for x in loop.state["recent_log"] if "failed" in x]
    assert len(lines) == 1, lines


class FakeIlo:
    def __init__(self, ok=True):
        self.ok, self.sent = ok, []

    def read_status(self):
        return {}

    def set_fan_floor_pct(self, pct):
        self.sent.append(pct)
        return self.ok


def test_a_stuck_loop_gets_the_failsafe_minimum_from_the_watchdog(monkeypatch):
    s = {**config.DEFAULTS, "failsafe_fan_pct": 60}
    monkeypatch.setattr(config, "load", lambda: dict(s))
    clock, ilo = [100.0], FakeIlo()
    wd = loop.Watchdog(ilo, clock=lambda: clock[0])
    with loop._lock:
        loop.state.update(ilo_want_pct=0, floor_pct=None, recent_log=[])
    clock[0] += loop.STUCK_SEC - 1
    wd.check()
    assert ilo.sent == []                                   # a slow pass is not a stuck loop
    clock[0] += 2
    wd.check()
    wd.check()
    assert ilo.sent == [60] and loop.state["phase"] == "failsafe"      # once, not on every check
    assert sum("has not finished a pass" in x for x in loop.state["recent_log"]) == 1
    wd.feed()
    assert wd.take() == 60 and wd.take() is None            # the loop is back and is told what iLO has
    assert any("running again" in x for x in loop.state["recent_log"])


def test_the_watchdog_never_lowers_the_minimum_and_retries_a_failed_patch(monkeypatch):
    s = {**config.DEFAULTS, "failsafe_fan_pct": 60}
    monkeypatch.setattr(config, "load", lambda: dict(s))
    clock, ilo = [0.0], FakeIlo(ok=False)
    wd = loop.Watchdog(ilo, clock=lambda: clock[0])
    with loop._lock:
        loop.state.update(ilo_want_pct=85, floor_pct=70)
    clock[0] += loop.STUCK_SEC + 1
    wd.check()
    wd.check()
    assert ilo.sent == [85, 85] and wd.forced is None       # iLO refused: asked again
    ilo.ok = True
    wd.check()
    wd.check()
    assert ilo.sent == [85, 85, 85] and wd.forced == 85


def test_after_a_stall_the_loop_steps_down_from_what_the_watchdog_set(monkeypatch):
    loop._workers.clear()
    ilo = FakeIlo()
    monkeypatch.setattr(loop._watchdog, "forced", 60)
    monkeypatch.setattr(loop._watchdog, "tripped", True)
    s = {**config.DEFAULTS, "evidence_enabled": False, "heat_enabled": False}
    monkeypatch.setattr(config, "load", lambda: dict(s))
    monkeypatch.setattr(ilo_fan, "get_gpu_sensors", lambda: [dict(A), dict(B)])
    monkeypatch.setattr(models, "fresh", lambda: {})
    monkeypatch.setattr(loop, "gpu_procs", lambda: set())
    monkeypatch.setattr(loop, "time", FakeTime(30))
    with pytest.raises(Stop):
        loop.run_forever(ilo)
    loop._workers.clear()
    # Cool cards: without the adopt the loop would have sent 0 at once.
    assert loop.state["floor_pct"] == 60 and loop.state["phase"] == "hold"
    assert 0 not in ilo.sent


def test_stopping_leaves_ilo_at_the_failsafe_minimum_unless_paused(monkeypatch):
    s = {**config.DEFAULTS, "failsafe_fan_pct": 60}
    monkeypatch.setattr(config, "load", lambda: dict(s))
    with loop._lock:
        loop.state.update(ilo_want_pct=0, floor_pct=0)
    ilo = FakeIlo()
    loop._on_exit(ilo)
    with loop._lock:
        loop.state.update(ilo_want_pct=90)
    loop._on_exit(ilo)
    s["paused"] = True
    loop._on_exit(ilo)
    assert ilo.sent == [60, 90]
