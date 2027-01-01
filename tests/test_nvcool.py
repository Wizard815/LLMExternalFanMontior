import subprocess

import config
import nvcool

S = {**nvcool.DEFAULTS, "nv_enabled": True}


def card(temp=40, power=10.0, busy=0.0):
    return [{"name": "Tesla P4", "temp_c": temp, "power_w": power, "busy_pct": busy}]


def run(cooler, cards, start, seconds, floor=31):
    out = 0
    for t in range(start, start + seconds):
        out = cooler.decide(cards, floor, float(t), S)
    return out


def test_idle_or_off_asks_for_nothing():
    c = nvcool.Cooler()
    assert run(c, card(), 0, 10) == 0
    assert c.decide(card(power=60), 31, 20.0, {**S, "nv_enabled": False}) == 0
    assert c.decide([], 31, 21.0, S) == 0


def test_work_ramps_up_from_the_floor_holds_then_steps_down():
    c = nvcool.Cooler()
    assert c.decide(card(power=40, busy=3), 31, 0.0, S) == 36
    assert c.decide(card(power=40, busy=3), 31, 0.5, S) == 36      # one step a second
    assert run(c, card(power=40, busy=3), 1, 5) == 45
    assert run(c, card(), 6, 100) == 45                    # held after the work
    assert run(c, card(), 106, 25) == 40                   # hold over: one step at a time
    assert run(c, card(), 131, 40) == 0                    # back to the floor


def test_busy_engine_counts_and_heat_goes_past_the_working_speed():
    c = nvcool.Cooler()
    assert run(c, card(busy=30), 0, 10) == 45
    assert run(c, card(temp=88, power=50), 10, 30) == 100


def test_a_loaded_model_that_only_draws_power_is_not_work():
    c = nvcool.Cooler()
    assert run(c, card(temp=45, power=25), 0, 60) == 0


def test_drawing_power_while_heating_up_is_work():
    c = nvcool.Cooler()
    c.decide(card(temp=36, power=25), 31, 0.0, S)
    assert c.decide(card(temp=39, power=25), 31, 6.0, S) == 36


def test_parse_takes_the_busiest_engine_and_skips_unsupported():
    got = nvcool.parse("Tesla P4, 51, 25.3, 3, 80, [N/A]\n")
    assert got == [{"name": "Tesla P4", "temp_c": 51.0, "power_w": 25.3, "busy_pct": 80.0}]


def test_reader_drops_the_extra_fields_an_old_driver_refuses(monkeypatch):
    def fake(fields):
        if len(fields) > 4:
            raise subprocess.CalledProcessError(2, "nvidia-smi")
        return "Tesla P4, 40, 7.0, 0\n"
    monkeypatch.setattr(nvcool, "read_smi", fake)
    r = nvcool.Reader()
    r.poll(100.0)
    assert r.cards(101.0)[0]["temp_c"] == 40
    assert r.cards(100.0 + nvcool.STALE_SEC + 1) == []


def test_settings_are_off_by_default_and_kept_in_order():
    assert config.DEFAULTS["nv_enabled"] is False
    d = {**config.DEFAULTS, "nv_start_c": 80, "nv_full_c": 70}
    assert config._fix_order(d)["nv_full_c"] == 81


def test_parse_keeps_a_card_whose_name_has_a_comma():
    fields = ["name", "temperature.gpu", "power.draw", "utilization.gpu"]
    got = nvcool.parse("Tesla P4, rev 2, 51, 25.3, 3\n", fields)
    assert got == [{"name": "Tesla P4, rev 2", "temp_c": 51.0, "power_w": 25.3, "busy_pct": 3.0}]
    assert nvcool.parse("Tesla P4, 51, 25.3, 3\n", fields)[0]["name"] == "Tesla P4"


def test_lost_readings_while_working_hold_then_step_down_not_drop():
    c = nvcool.Cooler()
    assert run(c, card(temp=88, power=50, busy=90), 0, 30) == 100
    assert c.decide([], 31, 30.0, S) == 100                # nvidia-smi hung: not straight to 0
    assert "no NVIDIA reading" in c.why
    assert run(c, [], 31, 110) == 100                      # held nv_hold_sec after the last work
    assert 0 < run(c, [], 141, 60) < 100                   # then down a step at a time
    assert run(c, [], 201, 400) == 0
    assert c.decide([], 31, 700.0, S) == 0
