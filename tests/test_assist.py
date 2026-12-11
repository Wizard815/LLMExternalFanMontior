"""assist.py (same file on ATX-AMD and ILO-AMD): system fans as the GPU fans' counterweight, or on their own curve."""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("SETTINGS_PATH", os.path.join(tempfile.mkdtemp(), "settings.json"))

import assist  # noqa: E402
import config  # noqa: E402

S = {**config.DEFAULTS, "assist_enabled": True, "hold_sec": 30, "step_down_sec": 10, "step_down_pct": 10,
     "quantize_pct": 5}


def test_off_leaves_the_system_fans_alone():
    a = assist.Assist()
    assert a.decide(96, 100, 0, {**S, "assist_enabled": False}) == (0, "off", "")


def test_waits_for_the_gpu_fan_before_helping():
    a = assist.Assist()
    pct, ph, why = a.decide(92, 80, 0, S)
    assert (pct, ph) == (0, "ready") and "GPU fan" in why
    pct, ph, _ = a.decide(92, 100, 1, S)
    assert (pct, ph) == (65, "assist")            # 40 + 2/5 of 60 = 64 -> 65


def test_ramps_to_full_at_assist_full_and_counterweights_regardless():
    a = assist.Assist()
    assert a.decide(95, 100, 0, S)[0] == 100
    b = assist.Assist()
    assert b.decide(95.5, 60, 0, S)[:2] == (100, "assist")    # past full: helps even if the GPU fan reads low


def test_no_flapping_until_cool_then_hold_then_step_down():
    a = assist.Assist()
    a.decide(93, 100, 0, S)                       # 40 + 3/5 of 60 = 76 -> 80%
    assert a.decide(89, 100, 1, S)[:2] == (80, "assist")     # under start, over release: keep
    assert a.decide(85, 100, 2, S)[:2] == (80, "hold")
    assert a.decide(85, 100, 20, S)[:2] == (80, "hold")
    assert a.decide(85, 100, 32, S)[:2] == (70, "ramp")      # 30 s cool: first step
    assert a.decide(85, 100, 35, S)[0] == 70                 # every step_down_sec
    assert a.decide(85, 100, 42, S)[0] == 60
    assert a.decide(85, 100, 52, S)[0] == 50
    assert a.decide(85, 100, 62, S)[0] == 40
    assert a.decide(85, 100, 72, S)[:2] == (0, "ready")      # below assist_min_pct: hand back
    assert a.decide(88, 100, 73, S)[0] == 0


def test_heat_again_during_ramp_goes_straight_up():
    a = assist.Assist()
    a.decide(93, 100, 0, S)
    a.decide(85, 100, 1, S); a.decide(85, 100, 32, S)
    assert a.decide(94, 100, 33, S)[:2] == (90, "assist")


def test_failsafe_helps_at_failsafe_speed():
    a = assist.Assist()
    assert a.decide(None, None, 0, S, failsafe=True)[:2] == (60, "assist")


def test_own_curve_mode():
    s = {**S, "assist_mode": "curve", "system_thresholds": [[75, 0], [80, 30], [84, 45], [88, 65], [92, 100], [95, 100]]}
    a = assist.Assist()
    assert a.decide(70, 0, 0, s)[:2] == (0, "ready")
    assert a.decide(86, 30, 1, s)[:2] == (55, "curve")       # no need for a maxed GPU fan
    assert a.decide(80, 30, 2, s)[:2] == (55, "hold")
    assert a.decide(80, 30, 32, s)[:2] == (45, "ramp")
    assert a.decide(80, 30, 42, s)[0] == 35
    assert a.decide(80, 30, 52, s)[0] == 30                  # stops at what the curve wants


def test_fans_maxed_for_heat_ease():
    assert assist.fans_maxed(100, None, {"assist_enabled": False})
    assert not assist.fans_maxed(95, None, {"assist_enabled": False})
    assert not assist.fans_maxed(100, 80, {"assist_enabled": True})
    assert assist.fans_maxed(100, 100, {"assist_enabled": True})


def test_settings_keep_the_temperatures_in_order():
    s = config.save({"assist_start_c": 92, "assist_full_c": 90, "assist_release_c": 95, "assist_mode": "curve"})
    assert s["assist_full_c"] == 93 and s["assist_release_c"] == 91 and s["assist_mode"] == "curve"
    import pytest
    with pytest.raises(ValueError):
        config.save({"assist_mode": "both"})
    with pytest.raises(ValueError):
        config.save({"system_thresholds": [[1, 2]]})
