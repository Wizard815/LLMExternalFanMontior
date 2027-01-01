import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["SETTINGS_PATH"] = os.path.join(tempfile.mkdtemp(), "settings.json")

import config  # noqa: E402
import loop    # noqa: E402
import models  # noqa: E402

S = {**config.DEFAULTS, "target_c": 85, "hbm_target_c": 85, "deadband_c": 5, "emergency_over_c": 8,
     "raise_every_sec": 5, "raise_pct_per_c": 2.5, "hold_sec": 45, "step_down_sec": 20, "step_down_pct": 5,
     "idle_step_down_sec": 5, "busy_floor_pct": 0, "min_fan_pct": 0, "quantize_pct": 5,
     "approach_c": 0, "max_step_pct": 25}   # approach off here; its own tests below


def test_hottest_picks_the_sensor_closest_to_its_target():
    gpus = [{"card": "a", "fan_curve_c": 80, "fan_curve_kind": "junction", "memory_c": 83},
            {"card": "b", "fan_curve_c": 84, "fan_curve_kind": "junction", "memory_c": 70}]
    h = loop.hottest(gpus, {**S, "hbm_target_c": 80})
    assert (h["card"], h["source"], h["over"]) == ("a", "HBM", 3)
    h = loop.hottest(gpus, S)
    assert (h["card"], h["source"], h["over"]) == ("b", "junction", -1)
    assert loop.hottest([], S) == {}


def test_card_crit_caps_the_target():
    gpus = [{"card": "a", "fan_curve_c": 80, "memory_c": 88, "memory_crit_c": 90}]
    h = loop.hottest(gpus, {**S, "hbm_target_c": 92})
    assert h["target"] == 90 - config.CRIT_MARGIN_C and h["source"] == "HBM" and h["over"] == 3


def test_under_target_leaves_ilo_alone():
    c = loop.FloorController(); c.commit(0)
    assert c.decide(-15, 0, S, baseline=20) == (0, "ilo", 0, 0)
    assert c.decide(-0.5, 1, S, baseline=20)[1] == "ilo"     # 70 C on an 85 C target: nothing to do


def test_takeover_starts_from_what_the_fans_already_do():
    c = loop.FloorController(); c.commit(0)
    d, ph, _, _ = c.decide(1, 0, S, baseline=20, fans_now=32)
    assert (d, ph) == (40, "raise")            # 32 + 5 -> 40, never a no-op at or below iLO's own speed
    c.commit(d)
    assert c.decide(2, 2, S, baseline=20)[:2] == (40, "raise")     # waits raise_every_sec
    d, ph, _, _ = c.decide(4, 5, S, baseline=20); assert d == 50       # 4 C over -> +10 %
    c.commit(d)


def test_big_overshoot_raises_more_and_emergency_is_100():
    c = loop.FloorController(); c.commit(30)
    d, _, _, _ = c.decide(7, 0, S, baseline=20); assert d == 50        # +17.5 -> 50
    c.commit(d)
    assert c.decide(9, 1, S, baseline=20)[:2] == (100, "emergency")


def test_steady_inside_deadband_then_hold_then_ramp_then_handoff():
    c = loop.FloorController(); c.commit(40)
    assert c.decide(-3, 0, S, baseline=20)[:2] == (40, "steady")      # settled: no hunting
    d, ph, cd, _ = c.decide(-10, 1, S, baseline=20); assert (d, ph, cd) == (40, "hold", 45)
    d, ph, _, _ = c.decide(-10, 46, S, baseline=20); assert (d, ph) == (35, "ramp"); c.commit(d)
    assert c.decide(-10, 50, S, baseline=20)[0] == 35                  # waits step_down_sec
    d, _, _, _ = c.decide(-10, 66, S, baseline=20); assert d == 30; c.commit(d)
    d, _, _, _ = c.decide(-10, 86, S, baseline=20); assert d == 25; c.commit(d)
    d, _, _, _ = c.decide(-10, 106, S, baseline=20); assert d == 0; c.commit(d)   # 20 would change nothing
    assert c.decide(-10, 107, S, baseline=20)[:2] == (0, "ilo")


def test_never_steps_down_while_heating():
    c = loop.FloorController(); c.adopt(50, 0)
    assert c.decide(-8, 100, S, rate=1)[:2] == (50, "steady")
    assert c.decide(-8, 101, S)[:2] == (45, "ramp")   # the hold ran from adopt() at 0


def test_predicted_overshoot_raises_early():
    c = loop.FloorController(); c.commit(0)
    d, ph, _, _ = c.decide(-2, 0, S, predicted=1, baseline=20, fans_now=20)
    assert (d, ph) == (25, "raise")


def test_busy_no_longer_slows_steps_and_idle_skips_hold():
    c = loop.FloorController(); c.adopt(40, 0)
    d, ph, _, _ = c.decide(-20, 45, S, busy=True); assert (d, ph) == (35, "ramp"); c.commit(d)
    assert c.decide(-20, 60, S, busy=True)[0] == 35                    # step_down_sec, busy or not
    assert c.decide(-20, 66, S, busy=True)[0] == 30
    c = loop.FloorController(); c.adopt(40, 0)
    d, ph, _, _ = c.decide(-20, 1, S, idle=True); assert (d, ph) == (35, "ramp"); c.commit(d)
    assert c.decide(-20, 6, S, idle=True)[0] == 30                     # every idle_step_down_sec


def test_busy_floor_spins_up_before_the_heat_and_pins_the_ramp():
    s = {**S, "busy_floor_pct": 35}
    c = loop.FloorController(); c.commit(0)
    d, ph, _, _ = c.decide(-30, 0, s, busy=True, baseline=20); assert (d, ph) == (35, "approach"); c.commit(d)
    assert c.decide(-30, 200, s, busy=True, baseline=20)[:2] == (35, "steady")
    assert c.decide(-30, 400, s, busy=False, baseline=20)[:2] == (30, "ramp")   # long since cool: no extra hold
    assert c.decide(-30, 0, {**s, "busy_floor_pct": 0}, busy=True, baseline=20)[0] == 35   # off: no raise


def test_activity_from_gpus_and_argos():
    assert loop.activity([], {}) == (False, False, "")
    busy, idle, why = loop.activity(["card1"], {"inflight": 2, "loading": [], "idle": False})
    assert busy and not idle and "card1" in why and "2 requests" in why
    assert loop.activity([], {"inflight": 0, "loading": [], "idle": True})[:2] == (False, True)
    assert loop.activity(["card1"], {"inflight": 0, "loading": [], "idle": True})[1] is False


def test_argos_summary():
    running = {"running": [{"model": "qwen3-30b", "state": "ready"}, {"model": "p4-whisper", "state": "starting"}]}
    inflight = {"requests": [{"model": "qwen3-30b"}, {"model": "p4-whisper"}]}
    f = models.summarize(running, inflight, models.wanted_list({"argos_models": "Qwen, gemma"}))
    assert [m["model"] for m in f["models"]] == ["qwen3-30b"] and f["inflight"] == 1 and f["busy"] and not f["idle"]
    f = models.summarize({"running": [{"model": "p4-whisper", "state": "starting"}]}, {"requests": []}, ["qwen"])
    assert f["idle"] and not f["busy"]                                  # only other cards' models
    f = models.summarize({"running": [{"model": "m", "state": "starting"}]}, None, [])
    assert f["busy"] and f["loading"] == ["m"] and f["has_inflight_api"] is False
    f = models.summarize({"running": []}, {"requests": []}, [])
    assert f["idle"] and not f["busy"]


def test_trend_and_predict():
    tr = loop.Trend()
    for i in range(9):
        rate = tr.add(i * 0.5, -10 + i)                          # 2 C/s
    assert abs(rate - 2) < 1e-6
    assert loop.predict(-5, rate, {**S, "predict_sec": 3}) == 1
    assert loop.predict(-5, -1, {**S, "predict_sec": 3}) == -5


def test_settings_validation():
    s = config.save({"step_down_pct": 500, "bogus": 1, "perf_control": "true", "target_c": 120})
    assert s["step_down_pct"] == 100 and "bogus" not in s and s["perf_control"] is True and s["target_c"] == 95


def test_old_curve_settings_migrate():
    import json
    with open(config.SETTINGS_PATH, "w") as f:
        json.dump({"target_max_c": 78, "thresholds": [[60, 15]] * 6, "load_floor_pct": 45, "mem_offset_c": 11,
                   "hold_sec": 30, "presets": {"Old": {"thresholds": [[60, 15]] * 6, "load_floor_pct": 40}}}, f)
    config._cache["mtime"] = None
    s = config.load()
    assert "load_floor_pct" not in s and len(s["thresholds"]) == 6     # the curve is kept (cleaned) for curve mode
    assert s["target_c"] == config.DEFAULT_TARGET_C and s["hold_sec"] == 30
    assert s["presets"]["Old"]["thresholds"] == s["thresholds"] and s["presets"]["Old"]["busy_floor_pct"] == 0   # old preset loads


def test_presets_roundtrip():
    s = config.apply_preset("Quiet")
    assert config.active_preset(s) == "Quiet" and s["target_c"] == 90
    s = config.save({"busy_floor_pct": 33})
    assert config.active_preset(s) is None
    s = config.save_preset("Mine")
    assert config.active_preset(s) == "Mine"
    try:
        config.save_preset("Quiet"); assert False
    except ValueError:
        pass
    s = config.delete_preset("Mine")
    assert "Mine" not in s["presets"]


def test_overshoot_is_not_remembered_and_comes_back_down():
    c = loop.FloorController(); c.commit(75)                           # raised too far
    c.hot_ts = 0
    assert c.decide(-10, 30, S, busy=True, baseline=20)[:2] == (75, "hold")
    d, ph, _, _ = c.decide(-10, 46, S, busy=True, baseline=20); assert (d, ph) == (70, "ramp"); c.commit(d)
    d, _, _, _ = c.decide(-10, 66, S, busy=True, baseline=20); assert d == 65; c.commit(d)
    assert c.decide(-3, 90, S, busy=True, baseline=20)[:2] == (65, "steady")   # back in the band: stays


def test_no_work_and_cool_comes_down_fast():
    c = loop.FloorController(); c.adopt(40, 0)
    d, _, _, _ = c.decide(-12, 45, S); assert d == 35; c.commit(d)
    assert c.decide(-12, 50, S)[0] == 30                               # every idle_step_down_sec
    c = loop.FloorController(); c.adopt(40, 0)
    d, _, _, _ = c.decide(-7, 45, S); assert d == 35; c.commit(d)
    assert c.decide(-7, 50, S)[0] == 35                                # just under target: normal pace


def test_falling_after_a_raise_waits_instead_of_adding_more():
    c = loop.FloorController(); c.commit(50)
    c.last_raise_ts = 0
    assert c.decide(2, 10, S, rate=-0.5, baseline=20)[:2] == (50, "steady")
    assert c.decide(2, 11, S, rate=0.0, baseline=20)[0] == 55


def test_idle_sensor_flicker_does_not_stall_the_step_down():
    # 49/50 C flicker reads as "rising" now and then; far under target it must not block steps
    c = loop.FloorController(); c.adopt(40, 0)
    d, ph, _, _ = c.decide(-35, 45, S, rate=0.5); assert (d, ph) == (35, "ramp")
    c.commit(d)
    # near the target, rising still holds the speed
    c = loop.FloorController(); c.adopt(40, 0)
    assert c.decide(-6, 45, S, rate=0.5)[:2] == (40, "steady")


def test_guard_settings_validate():
    s = config.save({"guard_containers": "quartz, maya  bad/name", "guard_action": "STOP", "guard_limit_c": 200})
    assert s["guard_containers"] == ["quartz", "maya"] and s["guard_action"] == "stop" and s["guard_limit_c"] == 110
    try:
        config.save({"guard_action": "kill"}); assert False
    except ValueError:
        pass


def test_curve_mode_up_at_once_down_with_handoff():
    s = {**S, "control_mode": "curve"}
    assert loop.curve_pct(50, config.DEFAULT_CURVE) == 0
    assert loop.curve_pct(74, config.DEFAULT_CURVE) == 30
    c = loop.FloorController(); c.commit(0)
    assert c.decide_curve(10, 0, s, baseline=20)[:2] == (0, "ilo")          # under iLO's own speed
    d, ph, _, _ = c.decide_curve(48, 1, s, baseline=20); assert (d, ph) == (50, "raise"); c.commit(d)
    d, ph, cd, _ = c.decide_curve(30, 2, s, baseline=20); assert (d, ph, cd) == (50, "hold", 44)
    d, ph, _, _ = c.decide_curve(30, 47, s, baseline=20); assert (d, ph) == (45, "ramp"); c.commit(d)
    d, _, _, _ = c.decide_curve(0, 200, s, baseline=20, idle=True); assert d == 40; c.commit(40)
    c.commit(25)
    d, ph, _, _ = c.decide_curve(0, 300, s, baseline=20, idle=True); assert (d, ph) == (0, "ramp")


def test_curve_temp_and_saved_curve_kept():
    gpus = [{"card": "a", "fan_curve_c": 70, "memory_c": 65}]
    assert loop.curve_temp(gpus, 11)["temp"] == 76
    import json
    with open(config.SETTINGS_PATH, "w") as f:
        json.dump({"thresholds": [[55, 10], [65, 20], [75, 30], [85, 50], [92, 80], [97, 100]], "mem_offset_c": 9}, f)
    config._cache["mtime"] = None
    s = config.load()
    assert s["thresholds"][0] == [55, 10] and s["mem_offset_c"] == 9 and s["control_mode"] == "curve"
    assert config.save({"control_mode": "Targets"})["control_mode"] == "curve"   # targets mode removed


A = {**S, "approach_c": 20, "approach_pct": 45, "max_step_pct": 10}


def test_approach_ramps_with_the_heat_from_ilo():
    c = loop.FloorController()
    assert c.decide(-25, 0, A, baseline=5)[:2] == (0, "ilo")           # 60 C: iLO's job
    d, ph, _, _ = c.decide(-15, 1, A, baseline=5, fans_now=5)          # 70 C: a quarter of the way
    assert (d, ph) == (15, "approach"); c.commit(d)
    assert c.decide(-5, 3, A, baseline=5)[:2] == (15, "approach")      # waits raise_every_sec
    d, ph, _, _ = c.decide(-5, 7, A, baseline=5); assert (d, ph) == (25, "approach"); c.commit(d)   # +max_step
    d, _, _, _ = c.decide(-5, 13, A, baseline=5); assert d == 35; c.commit(d)   # the line says 35 at -5
    assert c.decide(-5, 19, A, baseline=5)[:2] == (35, "steady")


def test_raises_wait_for_the_fans_to_catch_up():
    c = loop.FloorController(); c.commit(40)
    d, ph, _, _ = c.decide(4, 0, A, baseline=5, fans_now=40); assert (d, ph) == (50, "raise"); c.commit(d)
    assert c.decide(4, 6, A, baseline=5, fans_now=41)[:2] == (50, "raise")   # still spinning up
    d, _, _, _ = c.decide(4, 7, A, baseline=5, fans_now=48); assert d == 60    # caught up: next raise
    c.commit(60)
    assert c.decide(4, 13, A, baseline=5, fans_now=40)[0] == 60
    assert c.decide(4, 22, A, baseline=5, fans_now=40)[0] == 70               # readback stale: go anyway


def test_request_spikes_under_target_do_not_ratchet_the_fans():
    # Chat load: junction jumps 72 -> 87 C in 3 s every 20 s, never reaching the
    # 90 C target. The look-ahead reads each jump as an overshoot; the floor
    # must settle, not climb toward 100%.
    s = {**config.DEFAULTS, "target_c": 90, "deadband_c": 6, "approach_c": 20, "approach_pct": 45,
         "predict_sec": 2, "hold_sec": 30, "step_down_sec": 15, "raise_every_sec": 8,
         "max_step_pct": 10, "min_fan_pct": 5, "quantize_pct": 5}

    def temp(t):
        p = t % 20
        return 72 + 5 * p if p < 3 else 87 - 4 * (p - 3) if p < 6 else 74

    c, tr, t, top = loop.FloorController(), loop.Trend(), 0.0, 0
    while t < 600:
        over = temp(t) - 90
        rate = tr.add(t, over)
        d, *_ = c.decide(over, t, s, predicted=loop.predict(over, rate, s), rate=rate,
                         busy=True, fans_now=c.floor)
        if d != c.floor:
            c.commit(d)
        if t > 120:
            top = max(top, c.floor)
        t += 0.5
    assert top <= 45


def test_cap_holds_the_minimum_until_it_gets_too_hot():
    s = {"fan_cap_pct": 40, "fan_cap_release_c": 95, "hold_sec": 30}
    c = loop.FanCap()
    assert c.apply(61, "raise", 92, s, 0) == 40
    assert c.apply(30, "raise", 92, s, 0) == 30
    assert c.apply(100, "emergency", 92, s, 1) == 100
    assert loop.FanCap().apply(60, "failsafe", None, s, 0) == 60
    assert loop.FanCap().apply(70, "raise", 92, {"fan_cap_pct": 100}, 0) == 70


def test_cap_stays_lifted_through_the_swings():
    # 95 / 89 / 96 / 90 every half second under load: once lifted, stay lifted
    s = {"fan_cap_pct": 40, "fan_cap_release_c": 95, "hold_sec": 30}
    c = loop.FanCap()
    assert c.apply(60, "raise", 92, s, 0) == 40
    assert c.apply(60, "raise", 95, s, 1) == 60
    assert c.apply(60, "steady", 89, s, 1.5) == 60
    assert c.apply(60, "steady", 90, s, 30) == 60
    assert c.apply(60, "ramp", 85, s, 31.5) == 40   # 30 s under 95: capped again


def test_cap_survives_a_reload():
    # "max_fan_pct" is an obsolete key that load() drops: the cap once vanished on restart.
    config.save({"fan_cap_pct": 40, "fan_cap_release_c": 95})
    config._cache["mtime"] = None
    s = config.load()
    assert s["fan_cap_pct"] == 40 and s["fan_cap_release_c"] == 95


def test_gpu_programs_are_read_from_the_kernel_list(tmp_path):
    for pid, vram in (("10", "4096"), ("11", "0")):
        (tmp_path / pid).mkdir()
        (tmp_path / pid / "vram_1234").write_text(vram)
    assert loop.gpu_procs(str(tmp_path)) == {"10"}
    assert loop.gpu_procs(str(tmp_path / "missing")) == set()


def test_a_new_gpu_program_counts_as_busy_for_a_while():
    watch, s = loop.ProcWatch(), {"gpu_proc_boost_sec": 30}
    assert not watch.update({"10"}, 100, s)          # already there at start
    assert watch.update({"10", "12"}, 101, s)
    assert watch.update({"10", "12"}, 130, s)
    assert not watch.update({"10", "12"}, 132, s)


def test_a_card_that_stops_reporting_is_missed_after_the_failsafe_polls():
    s = {**config.DEFAULTS, "failsafe_after_polls": 3}
    a, b = {"pci": "0000:88:00.0", "card": "card1"}, {"pci": "0000:b1:00.0", "card": "card3"}
    lost = loop.LostCards()
    assert lost.update([a, b], s) == []
    assert lost.update([a], s) == [] and lost.update([a], s) == []
    assert lost.update([a], s) == ["card3"]
    assert lost.update([a, b], s) == []


def test_a_reading_without_a_pci_address_is_the_same_card_not_a_new_one():
    """One poll through the rocm-smi fallback (card names only) must not leave
    a second entry behind that sysfs never feeds again."""
    s = {**config.DEFAULTS, "failsafe_after_polls": 2}
    a, b = {"pci": "0000:88:00.0", "card": "card1"}, {"pci": "0000:b1:00.0", "card": "card3"}
    lost = loop.LostCards()
    assert lost.update([a, b], s) == []
    assert lost.update([{"card": "card1"}, {"card": "card3"}], s) == []      # fallback poll
    for _ in range(5):
        assert lost.update([a, b], s) == []
    # and the other way round: started on the fallback, then sysfs came up
    lost = loop.LostCards()
    assert lost.update([{"card": "card1"}, {"card": "card3"}], s) == []
    for _ in range(5):
        assert lost.update([a, b], s) == []
    # a card that really goes is still missed, on either path
    assert lost.update([a], s) == [] and lost.update([{"card": "card1"}], s) == ["card3"]
