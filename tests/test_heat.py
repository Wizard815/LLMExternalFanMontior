import gzip
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["SETTINGS_PATH"] = os.path.join(tempfile.mkdtemp(), "settings.json")

import config    # noqa: E402
import evidence  # noqa: E402
import guard     # noqa: E402
import heat      # noqa: E402

S = {**config.DEFAULTS}
P = "0000:88:00.0"


def g(j=60.0, m=60.0):
    return {"card": "card1", "pci": P, "junction_c": j, "memory_c": m}


def test_defaults_sane():
    assert S["heat_enabled"] and S["evidence_enabled"]
    assert S["heat_relax_junction_c"] < S["heat_junction_c"] < S["heat_hard_junction_c"]
    assert S["heat_relax_memory_c"] < S["heat_memory_c"] < S["heat_hard_memory_c"] <= S["guard_memory_c"]


def test_soft_strain_waits_for_uncapped_fans_and_time():
    h = heat.HeatEase(writer=lambda *a: None)
    assert h.decide(g(98), S, 0, fans_uncapped=False, busy=True) is None   # fans still capped: let them try
    assert h.decide(g(98), S, 1, fans_uncapped=True, busy=True) is None    # strained, but not long enough
    d = h.decide(g(98), S, 1 + S["heat_after_sec"], fans_uncapped=True, busy=True)
    assert d and d[0] == 1


def test_hard_limit_steps_at_once_even_capped():
    h = heat.HeatEase(writer=lambda *a: None)
    d = h.decide(g(60, S["heat_hard_memory_c"]), S, 100, fans_uncapped=False, busy=True)
    assert d and d[0] == 1 and "hard" in d[1]


def test_one_step_at_a_time_then_top():
    h = heat.HeatEase(writer=lambda *a: None)
    t = 1000.0
    assert h.decide(g(103), S, t, True, True)[0] == 1
    h.commit(P, 1, t)
    assert h.decide(g(103), S, t + 1, True, True) is None          # held heat_after_sec first
    assert h.decide(g(103), S, t + S["heat_after_sec"], True, True)[0] == 2
    h.commit(P, 2, t + S["heat_after_sec"])
    assert h.decide(g(103), S, t + 100, True, True) is None         # 2 is the top; guard takes over


def test_relax_one_level_after_cool_period_under_load():
    h = heat.HeatEase(writer=lambda *a: None)
    h.commit(P, 2, 0)
    assert h.decide(g(80, 70), S, 10, True, True) is None           # cool timer starts
    assert h.decide(g(80, 70), S, 10 + S["heat_relax_sec"] - 1, True, True) is None
    assert h.decide(g(80, 70), S, 10 + S["heat_relax_sec"], True, True)[0] == 1


def test_warm_but_not_strained_does_not_relax():
    h = heat.HeatEase(writer=lambda *a: None)
    h.commit(P, 1, 0)
    for t in range(1, 400, 10):
        assert h.decide(g(92, 70), S, t, True, True) is None


def test_idle_and_cool_goes_straight_back_to_normal():
    h = heat.HeatEase(writer=lambda *a: None)
    h.commit(P, 2, 0)
    assert h.decide(g(50, 50), S, 5, True, busy=False)[0] == 0


def test_set_tracks_held_and_survives_write_error():
    calls = []
    h = heat.HeatEase(writer=lambda pci, lvl: calls.append((pci, lvl)))
    h._set(P, 1, 0, "x", lambda m: None)
    assert P in heat.held_cards() and calls == [(P, 1)]
    h._set(P, 0, 1, "x", lambda m: None)
    assert P not in heat.held_cards()

    def boom(pci, lvl):
        raise OSError("ro")
    h2 = heat.HeatEase(writer=boom)
    logs = []
    h2._set(P, 1, 0, "x", logs.append)
    assert P not in heat.held_cards() and "could not" in logs[0]


def test_guard_trips_on_hbm():
    hot = guard.hot_cards([{"card": "card1", "junction_c": 80, "memory_c": 93}], 100, 93)
    assert hot == [("card1", 93)]
    assert guard.hot_cards([{"card": "card1", "junction_c": 80, "memory_c": 93}], 100) == []


def test_build_sample_joins_cards_and_argos():
    gpus = [{"card": "card1", "pci": P, "edge_c": 66.04, "junction_c": 97.0, "memory_c": 90.0,
             "power_w": 219.4, "busy_pct": 99, "mclk_mhz": 1180.0}]
    cards = [{"pci": P, "cap_w": 178.0, "sclk_mhz": 1800, "perf_level": "high", "vram_used_mib": 13307}]
    s = evidence.build_sample(1.0, gpus, cards, {P: {"level": 1}}, {"floor": 40},
                              {"ok": True, "inflight": 2, "apps": ["Studio"], "queued": 0})
    r = s["gpus"][0]
    assert r["junction"] == 97.0 and r["cap_w"] == 178.0 and r["sclk"] == 1800 and r["heat"] == 1
    assert r["vram_mib"] == 13307 and r["mclk"] == 1180
    assert s["argos"] == {"ok": True, "inflight": 2, "apps": ["Studio"]}
    json.dumps(s)


def test_housekeep_gzips_old_and_drops_expired(monkeypatch=None):
    d = tempfile.mkdtemp()
    evidence.DIR = d
    now = 1_800_000_000.0
    today = evidence._day(now)
    yday = evidence._day(now - 86400)
    old = evidence._day(now - 40 * 86400)
    for day in (today, yday, old):
        with open(os.path.join(d, f"samples-{day}.jsonl"), "w") as f:
            f.write("{}\n")
    evidence.housekeep(30, now)
    names = sorted(os.listdir(d))
    assert f"samples-{today}.jsonl" in names
    assert f"samples-{yday}.jsonl.gz" in names and f"samples-{yday}.jsonl" not in names
    assert not any(old in n for n in names)
    with gzip.open(os.path.join(d, f"samples-{yday}.jsonl.gz")) as f:
        assert f.read() == b"{}\n"
