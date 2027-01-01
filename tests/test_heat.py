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

S = {**config.DEFAULTS, "heat_core_c": 0}
CORE = {**config.DEFAULTS}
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


def test_core_steps_start_at_93_and_go_one_at_a_time():
    h = heat.HeatEase(writer=lambda *a: None)
    assert h.decide(g(92), CORE, 100, fans_uncapped=False, busy=True) is None
    assert h.decide(g(93), CORE, 101, False, True)[0] == 1
    h.commit(P, 1, 101)
    assert h.decide(g(93), CORE, 102, False, True) is None
    assert h.decide(g(93), CORE, 103, False, True)[0] == 2


def test_at_95_the_core_goes_straight_to_the_lowest_state():
    h = heat.HeatEase(writer=lambda *a: None)
    d = h.decide(g(95), CORE, 100, False, True)
    assert d[0] == heat.MEM_TOP + heat.CORE_FLOOR and "emergency" in d[1]
    h.commit(P, d[0], 100)
    assert h.decide(g(99), CORE, 200, False, True) is None


def test_the_guard_fires_on_a_faked_100_and_kills_with_no_grace():
    calls = []
    s = {**config.DEFAULTS, "guard_enabled": True, "guard_containers": ["a", "b"]}
    gd = guard.Guard(docker=lambda method, path, **k: calls.append(path) if method == "POST" else None)
    guard.DOCKER_URL, old = "http://gate", guard.DOCKER_URL
    try:
        gd._running = lambda names: names
        gd.check([g(99)], s, 100, lambda m: None)
        assert calls == []
        gd.check([g(100)], s, 101, lambda m: None)
    finally:
        guard.DOCKER_URL = old
    assert sorted(calls) == ["/containers/a/restart?t=0", "/containers/b/restart?t=0"]


def test_core_steps_come_back_after_cooling():
    h = heat.HeatEase(writer=lambda *a: None)
    h.commit(P, 4, 0)
    assert h.decide(g(91), CORE, 20, False, True) is None       # still close: stay
    assert h.decide(g(88), CORE, 30, False, True) is None
    assert h.decide(g(88), CORE, 40, False, True)[0] == 3


def test_apply_level_drops_top_core_states(tmp_path, monkeypatch):
    import power
    dev = tmp_path
    (dev / "pp_dpm_sclk").write_text("".join(f"{i}: {700 + i * 100}Mhz\n" for i in range(9)))
    (dev / "pp_dpm_mclk").write_text("0: 350Mhz\n1: 800Mhz\n2: 1000Mhz *\n")
    (dev / "power_dpm_force_performance_level").write_text("high")
    monkeypatch.setattr(power, "cards", lambda: [{"pci": P, "_dev": str(dev)}])
    written = {}
    monkeypatch.setattr(heat, "_w", lambda path, v: written.__setitem__(os.path.basename(path), v))
    heat.apply_level(P, 5)
    assert written["pp_dpm_sclk"] == "0 1 2 3 4 5" and written["pp_dpm_mclk"] == "0 1"
    heat.apply_level(P, 1)
    assert written["pp_dpm_sclk"] == "0 1 2 3 4 5 6 7 8"
    monkeypatch.setitem(power.limits, P, 1200)       # Argos's own clock limit is kept
    heat.apply_level(P, 3)
    assert written["pp_dpm_sclk"] == "0 1 2 3 4"


def test_the_guard_fires_early_on_a_fast_climb_only_near_the_limit():
    gd = guard.Guard()
    s = {**config.DEFAULTS}
    assert gd._rising([g(90)], s, 0) == [] and gd._rising([g(95)], s, 0.5) == []   # fast, but far under
    assert gd._rising([g(96)], s, 5) == []
    assert gd._rising([g(97)], s, 5.5) == []                                       # only 1 C
    assert gd._rising([g(99)], s, 5.9) == [("card1", 99)]
    assert gd._rising([g(99)], s, 20) == []                                        # steady at 99
