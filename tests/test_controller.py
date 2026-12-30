import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["SETTINGS_PATH"] = os.path.join(tempfile.mkdtemp(), "settings.json")

import config  # noqa: E402
import loop    # noqa: E402

S = {**config.DEFAULTS, "hold_sec": 60, "step_down_sec": 15, "step_down_pct": 5, "min_fan_pct": 0, "quantize_pct": 5}


def test_target_rounds_up_and_load_wins():
    t, why = loop.compute_target(72, [], S)          # curve 80..90 between 67 and 73 -> 88.3 -> 90
    assert t == 90 and "curve" in why
    t, why = loop.compute_target(50, ["card1"], S)
    assert t == S["load_floor_pct"] and "load" in why
    assert loop.compute_target(40, [], S) == (0, "below curve")


def test_control_temp_uses_hbm_offset():
    gpus = [{"card": "a", "fan_curve_c": 70, "memory_c": 65}, {"card": "b", "fan_curve_c": 74, "memory_c": 60}]
    assert loop.control_temp(gpus, 11) == (76, "a", "HBM 65 + 11")
    assert loop.control_temp(gpus, None) == (74, "b", "junction")
    assert loop.control_temp([], 11) == (None, None, None)


def test_fast_up_hold_then_ramp():
    c = loop.FloorController()
    d, ph, _ = c.decide(40, 0, S); assert (d, ph) == (40, "boost"); c.commit(d)
    d, ph, _ = c.decide(60, 1, S); assert d == 60; c.commit(d)
    d, ph, cd = c.decide(0, 2, S); assert (d, ph, cd) == (60, "hold", 59)
    d, ph, _ = c.decide(0, 61, S); assert (d, ph) == (55, "ramp"); c.commit(d)
    d, ph, _ = c.decide(0, 70, S); assert d == 55            # waits step_down_sec
    d, ph, _ = c.decide(0, 76, S); assert d == 50; c.commit(d)
    d, ph, _ = c.decide(70, 77, S); assert (d, ph) == (70, "boost")   # load returns: straight back up


def test_ramp_reaches_idle():
    c = loop.FloorController(); c.adopt(10, 0)
    d, ph, _ = c.decide(0, 61, S); assert d == 5; c.commit(d)
    d, ph, _ = c.decide(0, 76, S); assert d == 0; c.commit(d)
    d, ph, _ = c.decide(0, 77, S); assert (d, ph) == (0, "board")


def test_settings_validation():
    s = config.save({"step_down_pct": 500, "bogus": 1, "perf_control": "true"})
    assert s["step_down_pct"] == 100 and "bogus" not in s and s["perf_control"] is True
    s = config.save({"thresholds": [[90, 10], [50, 50], [60, 20], [70, 30], [80, 40], [100, 100]]})
    temps = [p[0] for p in s["thresholds"]]; pcts = [p[1] for p in s["thresholds"]]
    assert temps == sorted(temps) and pcts == sorted(pcts)


def test_old_settings_migrate():
    import json
    with open(config.SETTINGS_PATH, "w") as f:
        json.dump({"target_max_c": 78, "cooldown_sec": 60, "thresholds": [[1, 2]] * 7, "load_floor_pct": 45}, f)
    config._cache["mtime"] = None
    s = config.load()
    assert "target_max_c" not in s and s["load_floor_pct"] == 45 and s["thresholds"] == config.DEFAULT_CURVE


def test_hold_paused_while_rising():
    c = loop.FloorController(); c.adopt(60, 0)
    assert c.decide(40, 100, S, rising=True)[1] == "hold"      # 100 s later, but still heating
    d, ph, cd = c.decide(40, 101, S); assert (ph, cd) == ("hold", 59)


def test_handoff_jumps_once_below_baseline():
    c = loop.FloorController(); c.adopt(35, 0)
    d, ph, _ = c.decide(0, 61, S, baseline=20); assert d == 30; c.commit(d)
    d, ph, _ = c.decide(0, 76, S, baseline=20); assert d == 25; c.commit(d)
    d, ph, _ = c.decide(0, 91, S, baseline=20); assert d == 0; c.commit(d)   # 20 would change nothing
    assert c.decide(0, 92, S, baseline=20) == (0, "board", 0)


def test_no_takeover_below_baseline():
    c = loop.FloorController(); c.commit(0)
    assert c.decide(15, 0, S, baseline=20) == (0, "board", 0)    # the board already runs 20%
    d, ph, _ = c.decide(30, 1, S, baseline=20); assert (d, ph) == (30, "boost") and c.rise_ts == 1


def test_trend_and_predict():
    tr = loop.Trend()
    for i in range(9):
        rate = tr.add(i * 0.5, 60 + i)                          # 2 C/s
    assert abs(rate - 2) < 1e-6
    assert loop.predict(70, rate, {**S, "predict_sec": 3}) == 76
    assert loop.predict(70, -1, {**S, "predict_sec": 3}) == 70


def test_presets_roundtrip():
    s = config.apply_preset("Quiet")
    assert config.active_preset(s) == "Quiet"
    s = config.save({"load_floor_pct": 33})
    assert config.active_preset(s) is None
    s = config.save_preset("Mine")
    assert config.active_preset(s) == "Mine"
    try:
        config.save_preset("Quiet"); assert False
    except ValueError:
        pass
    s = config.delete_preset("Mine")
    assert "Mine" not in s["presets"]


def test_rising_jitter_pauses_but_does_not_restart_hold():
    c = loop.FloorController(); c.adopt(100, 0)
    t = 0.0
    for i in range(400):                      # 200 s of polls, every other one "rising"
        t += 0.5
        d, ph, _ = c.decide(5, t, S, rising=(i % 2 == 0))
        c.commit(d)
        if ph == "ramp":
            break
    assert ph == "ramp" and t < 130           # 60 s of non-rising time ~= 120 s wall clock


def test_boost_resets_hold_progress():
    c = loop.FloorController(); c.adopt(60, 0)
    c.decide(40, 50, S)                       # 50 s held
    c.decide(70, 51, S); c.commit(70)         # boost
    assert c.decide(40, 52, S)[2] == 59       # hold starts over


def test_ilo_setting_names_are_read_under_new_names():
    import json
    with open(config.SETTINGS_PATH, "w") as f:
        json.dump({"ilo_baseline_pct": 35, "ilo_poll_sec": 7}, f)
    config._cache["mtime"] = None
    s = config.load()
    assert s["board_baseline_pct"] == 35 and s["fan_poll_sec"] == 7
    assert "ilo_baseline_pct" not in s and "ilo_poll_sec" not in s


# --- ported from ILO-AMD (2026-12-11): Argos activity, fan cap, look-ahead limit, busy/idle steps ---

def test_activity_from_gpus_and_argos():
    assert loop.activity([], {}) == (False, False, "")
    busy, idle, why = loop.activity(["card2"], {"inflight": 2, "loading": [], "idle": False})
    assert busy and not idle and "card2" in why and "2 requests" in why
    assert loop.activity([], {"inflight": 0, "loading": [], "idle": True})[:2] == (False, True)
    assert loop.activity(["card2"], {"inflight": 0, "loading": [], "idle": True})[1] is False


def test_argos_request_in_flight_turns_the_load_floor_on():
    busy, _, why = loop.activity([], {"inflight": 1, "apps": ["faith"], "idle": False})
    t, reason = loop.compute_target(45, [why] if busy else [], S, why=why)
    assert t == S["load_floor_pct"] and "1 request in flight (faith)" in reason


def test_look_ahead_lifts_the_curve_by_max_step_only():
    s = {**S, "max_step_pct": 10}
    # measured 70 C is 85% on the codebox curve; a spike read ahead as 90 C would be 100%
    t, _ = loop.compute_target(90, [], s, rate=6.0, now_c=70)
    assert t == 95
    assert loop.compute_target(90, [], s)[0] == 100      # no measured temp given: unchanged
    assert loop.compute_target(70, [], s, now_c=72)[0] == loop.compute_target(70, [], s)[0]   # falling: no limit


def test_idle_skips_hold_and_steps_fast_busy_steps_slow():
    c = loop.FloorController()
    c.commit(80)
    s = {**S, "idle_step_down_sec": 5}
    d, ph, _ = c.decide(0, 0, s, idle=True); assert (d, ph) == (75, "ramp"); c.commit(d)
    assert c.decide(0, 4, s, idle=True)[0] == 75
    assert c.decide(0, 5, s, idle=True)[0] == 70
    c = loop.FloorController()
    c.commit(80)
    c.decide(0, 0, s, busy=True)                          # hold starts
    d, ph, _ = c.decide(0, 60, s, busy=True); assert (d, ph) == (75, "ramp"); c.commit(d)
    assert c.decide(0, 60 + 15, s, busy=True)[0] == 75     # 3 x step_down_sec while busy
    assert c.decide(0, 60 + 45, s, busy=True)[0] == 70


def test_cap_holds_the_floor_until_it_gets_too_hot():
    s = {"fan_cap_pct": 40, "fan_cap_release_c": 95, "hold_sec": 30}
    c = loop.FanCap()
    assert c.apply(61, "boost", 92, s, 0) == 40
    assert c.apply(30, "boost", 92, s, 0) == 30
    assert loop.FanCap().apply(60, "failsafe", None, s, 0) == 60
    assert loop.FanCap().apply(70, "boost", 92, {"fan_cap_pct": 100}, 0) == 70


def test_cap_stays_lifted_through_the_swings():
    s = {"fan_cap_pct": 40, "fan_cap_release_c": 95, "hold_sec": 30}
    c = loop.FanCap()
    assert c.apply(60, "boost", 92, s, 0) == 40
    assert c.apply(60, "boost", 95, s, 1) == 60
    assert c.apply(60, "hold", 89, s, 1.5) == 60
    assert c.apply(60, "hold", 90, s, 30) == 60
    assert c.apply(60, "ramp", 85, s, 31.5) == 40   # 30 s under 95: capped again


def test_cap_and_argos_settings_survive_a_reload():
    config.save({"fan_cap_pct": 40, "fan_cap_release_c": 95, "argos_url": "http://argos:8080", "argos_cards": "0=card2"})
    config._cache["mtime"] = None
    s = config.load()
    assert s["fan_cap_pct"] == 40 and s["fan_cap_release_c"] == 95
    assert s["argos_url"] == "http://argos:8080" and s["argos_cards"] == "0=card2"
    import pytest
    with pytest.raises(ValueError):
        config.save({"argos_url": "http://a\nb"})


def test_a_card_that_stops_reporting_is_missed_after_the_failsafe_polls():
    s = {**config.DEFAULTS, "failsafe_after_polls": 3}
    a, b = {"pci": "a", "card": "card1"}, {"pci": "b", "card": "card3"}
    lost = loop.LostCards()
    assert lost.update([a, b], s) == []
    assert lost.update([a], s) == [] and lost.update([a], s) == []
    assert lost.update([a], s) == ["card3"]
    assert lost.update([a, b], s) == []


def test_a_new_gpu_program_counts_as_busy(tmp_path):
    (tmp_path / "7").mkdir()
    (tmp_path / "7" / "vram_1").write_text("1024")
    (tmp_path / "8").mkdir()
    (tmp_path / "8" / "vram_1").write_text("0")
    assert loop.gpu_procs(str(tmp_path)) == {"7"}
    watch, s = loop.ProcWatch(), {**config.DEFAULTS, "gpu_proc_boost_sec": 30}
    assert not watch.update({"7"}, 0, s)          # already there at start
    assert watch.update({"7", "9"}, 10, s) and watch.update({"7", "9"}, 39, s)
    assert not watch.update({"7", "9"}, 41, s)


def test_a_stuck_loop_sends_every_fan_to_full_once():
    writes = []

    class Fans:
        def set_floors(self, gpu, system):
            writes.append((gpu, system))
            return True

    guard = loop.StuckGuard(Fans(), started=0)
    loop._forced.clear()
    guard.check(None, loop.STUCK_SEC - 1)
    guard.check(100, 110)
    assert writes == []
    guard.check(100, 100 + loop.STUCK_SEC)
    guard.check(100, 200)
    assert writes == [(100, 100)] and loop._forced.is_set()
    loop._forced.clear()
