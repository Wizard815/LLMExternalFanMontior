"""heat.py, power.py and perf.py write the same sysfs files: what one does must
not undo the other, and a write that fails must not be tried on every poll."""
import os
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("SETTINGS_PATH", os.path.join(tempfile.mkdtemp(), "settings.json"))
os.environ["FAN_BRIDGE_NO_LOOP"] = "1"

import config  # noqa: E402
import heat    # noqa: E402
import perf    # noqa: E402
import power   # noqa: E402
from test_power import LEVELS, _cap, _level, make_gpu  # noqa: E402

S = {**config.DEFAULTS}
P = "0000:03:00.0"
MCLK = "0: 152Mhz\n1: 552Mhz\n2: 1180Mhz *\n"
QUIET = lambda m: None  # noqa: E731


def _read(dev, name):
    with open(os.path.join(dev, name)) as f:
        return f.read()


@pytest.fixture
def gpu(monkeypatch, tmp_path):
    monkeypatch.setattr(power, "GPU_GLOB", os.path.join(str(tmp_path), "*"))
    monkeypatch.setattr(perf, "PERF_GLOB", os.path.join(str(tmp_path), "*", "power_dpm_force_performance_level"))
    monkeypatch.setattr(heat, "_pcis", {"ts": 0.0, "set": set()})
    power.limits.clear()
    power.prior.clear()
    heat.held.clear()
    dev, hw = make_gpu(str(tmp_path), "card1", P, cap=178)
    with open(os.path.join(dev, "pp_dpm_mclk"), "w") as f:
        f.write(MCLK)
    yield dev, hw
    power.limits.clear()
    power.prior.clear()
    heat.held.clear()


def test_lifting_no_clock_limit_leaves_heat_ease_in_place(gpu):
    """Argos sends sclk_mhz null with every profile. On an eased card that wrote
    "auto", which gave the card its memory overclock back while heat ease still
    counted it as eased."""
    dev, hw = gpu
    h = heat.HeatEase()
    h._set(P, 2, 100.0, "test", QUIET)
    assert _level(dev) == "manual" and _read(dev, "pp_dpm_mclk") == "0 1"
    applied, errors = power.apply({P: {"cap_w": 150, "sclk_mhz": None}}, control_c=80, log=QUIET)
    assert errors == [] and _cap(hw) == 150
    assert _level(dev) == "manual" and _read(dev, "pp_dpm_mclk") == "0 1"
    assert heat.held_cards() == {P}


def test_a_cap_cut_on_an_eased_card_is_not_refused_as_a_raise(gpu):
    """Hot and eased: "no clock limit" changes nothing there, so it must not turn
    a power cut into a refused raise."""
    dev, hw = gpu
    heat.HeatEase()._set(P, 1, 100.0, "test", QUIET)
    applied, errors = power.apply({P: {"cap_w": 125, "sclk_mhz": None}}, control_c=99, log=QUIET)
    assert errors == [] and _cap(hw) == 125 and _level(dev) == "manual"


def test_a_power_clock_limit_lifted_on_an_eased_card_keeps_manual(gpu):
    dev, _ = gpu
    power.apply({P: {"sclk_mhz": 1300}}, control_c=60, log=QUIET)
    heat.HeatEase()._set(P, 2, 100.0, "test", QUIET)
    assert _read(dev, "pp_dpm_sclk") == "0 1 2"            # heat ease keeps power's core limit
    with open(os.path.join(dev, "pp_dpm_sclk"), "w") as f:
        f.write(LEVELS)                                    # real sysfs always reads back the table
    _, errors = power.apply({P: {"sclk_mhz": None}}, control_c=60, log=QUIET)
    assert errors == [] and power.held_cards() == set()
    assert _level(dev) == "manual" and _read(dev, "pp_dpm_sclk") == "0 1 2 3 4 5 6 7 8"
    assert _read(dev, "pp_dpm_mclk") == "0 1"


def test_a_power_clock_request_keeps_heat_eases_core_steps(gpu, monkeypatch):
    """A limit set or lifted through /api/power rewrites the core mask; the
    clock steps heat ease took for a hot card must stay."""
    dev, _ = gpu
    real = power._read                                     # real sysfs reads back the table
    monkeypatch.setattr(power, "_read",
                        lambda p: LEVELS.strip() if p.endswith("pp_dpm_sclk") else real(p))
    heat.HeatEase()._set(P, heat.MEM_TOP + 3, 100.0, "test", QUIET)
    assert _read(dev, "pp_dpm_sclk") == "0 1 2 3 4 5"
    for ask in (1801, None):
        _, errors = power.apply({P: {"sclk_mhz": ask}}, control_c=93, log=QUIET)
        assert errors == [] and _read(dev, "pp_dpm_sclk") == "0 1 2 3 4 5"


def test_lifting_someone_elses_manual_is_still_a_raise_when_hot(gpu):
    dev, _ = gpu
    with open(os.path.join(dev, "power_dpm_force_performance_level"), "w") as f:
        f.write("manual")
    _, errors = power.apply({P: {"sclk_mhz": None}}, control_c=99, log=QUIET)
    assert "raise refused" in errors[0] and _level(dev) == "manual"


def test_the_level_the_card_had_comes_back_after_heat_ease(gpu):
    """The host pins "high". Heat ease wrote "auto" on the way out, and with
    perf-on-demand off nothing ever wrote "high" again."""
    dev, _ = gpu
    with open(os.path.join(dev, "power_dpm_force_performance_level"), "w") as f:
        f.write("high")
    h = heat.HeatEase()
    h._set(P, 1, 100.0, "test", QUIET)
    assert _level(dev) == "manual"
    h._set(P, 0, 200.0, "test", QUIET)
    assert _level(dev) == "high" and heat.held_cards() == set()


def test_the_level_the_card_had_comes_back_after_a_clock_limit(gpu):
    dev, _ = gpu
    with open(os.path.join(dev, "power_dpm_force_performance_level"), "w") as f:
        f.write("high")
    power.apply({P: {"sclk_mhz": 1300}}, control_c=60, log=QUIET)
    power.apply({P: {"sclk_mhz": None}}, control_c=60, log=QUIET)
    assert _level(dev) == "high"
    power.apply({P: {"sclk_mhz": None}}, control_c=60, log=QUIET)     # nothing of ours left: untouched
    assert _level(dev) == "high"


@pytest.mark.parametrize("bad", ["lots", True, -5, 0, float("nan"), float("inf"), [150], {"w": 1}])
def test_a_bad_cap_or_clock_is_an_error_not_a_crash(gpu, bad):
    """These were compared with the card's numbers before any check: a 500 from
    /api/power while hot or in failsafe."""
    dev, hw = gpu
    for want in ({"cap_w": bad}, {"sclk_mhz": bad}):
        applied, errors = power.apply({P: want}, control_c=99, failsafe=True, log=QUIET)
        assert applied == {} and "must be a positive number" in errors[0]
    assert _cap(hw) == 178 and _level(dev) == "auto"


def test_numbers_sent_as_text_work(gpu):
    dev, hw = gpu
    _, errors = power.apply({P: {"cap_w": "150", "sclk_mhz": "1300"}}, control_c=99, log=QUIET)
    assert errors == [] and _cap(hw) == 150 and _read(dev, "pp_dpm_sclk") == "0 1 2"


def test_range_error_reads_well_when_the_card_reports_no_minimum(gpu):
    dev, hw = gpu
    os.remove(os.path.join(hw, "power1_cap_min"))
    _, errors = power.apply({P: {"cap_w": 400}}, control_c=50, log=QUIET)
    assert "outside what the card allows (?-300 W)" in errors[0]


def test_zero_watts_is_a_reading(gpu):
    dev, hw = gpu
    with open(os.path.join(hw, "power1_average"), "w") as f:
        f.write("0")
    assert power.cards()[0]["power_w"] == 0.0


def test_heat_ease_backs_off_when_the_card_cannot_be_written():
    """A read-only /gpu mount: one try and one log line per heat_after_sec, not
    ten a second."""
    def boom(pci, lvl):
        raise OSError("read-only file system")
    heat.held.clear()
    h = heat.HeatEase(writer=boom)
    logs = []
    hot = {"card": "card1", "pci": P, "junction_c": 103.0, "memory_c": 60.0}
    orig, heat._vega_pcis = heat._vega_pcis, lambda: {P}
    try:
        t = 1000.0
        while t < 1000.0 + S["heat_after_sec"] - 0.05:
            h.update([hot], S, t, True, True, logs.append)
            t += 0.1
        assert len(logs) == 1 and "could not set" in logs[0]
        h.update([hot], S, 1000.0 + S["heat_after_sec"] + 0.1, True, True, logs.append)
        assert len(logs) == 2
        # the mount is fixed: the next try goes through
        h.writer = lambda pci, lvl: None
        h.update([hot], S, 1000.0 + 2 * S["heat_after_sec"] + 0.2, True, True, logs.append)
        assert heat.held_cards() == {P} and h.cards[P].failed_ts is None
    finally:
        heat._vega_pcis = orig
        heat.held.clear()


def test_heat_ease_off_backs_off_too():
    def boom(pci, lvl):
        raise OSError("not mounted")
    heat.held.clear()
    heat.held[P] = 2
    h = heat.HeatEase(writer=boom)
    logs = []
    try:
        for i in range(50):
            h.update([], {**S, "heat_enabled": False}, 1000.0 + i * 0.1, True, False, logs.append)
        assert len(logs) == 1
    finally:
        heat.held.clear()


def test_perf_backs_off_when_auto_cannot_be_written(monkeypatch):
    tried = []
    monkeypatch.setattr(perf, "_perf_files", lambda: {"card1": "/nope"})
    monkeypatch.setattr(perf, "set_level", lambda level: tried.append(level) or level == "high")
    s = {"perf_control": True, "perf_idle_sec": 0}
    idle = [{"busy_pct": 0, "power_w": 10}]
    p = perf.PerfController()
    logs = []
    for i in range(100):
        p.update(idle, s, 1000.0 + i * 0.1, logs.append)
    assert tried == ["auto", "high"] and p.mode == "high" and len(logs) == 1
    p.update(idle, s, 1000.0 + perf.RETRY_SEC + 1, logs.append)
    assert tried == ["auto", "high", "auto", "high"]
