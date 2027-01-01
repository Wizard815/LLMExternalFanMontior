"""Settings file handling: whatever is on disk, load() must hand the loop a
full, sane settings dict and never raise."""
import json
import os
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("SETTINGS_PATH", os.path.join(tempfile.mkdtemp(), "settings.json"))

import config  # noqa: E402


@pytest.fixture
def path(tmp_path, monkeypatch):
    p = tmp_path / "settings.json"
    monkeypatch.setattr(config, "SETTINGS_PATH", str(p))
    monkeypatch.setattr(config, "_cache", {"mtime": None, "data": None})
    return p


@pytest.mark.parametrize("text", ["[]", "null", "3", '"x"', "", "{\"hold_sec\": 3", "\x00\x00\x00"])
def test_a_file_that_is_not_a_settings_object_gives_the_defaults_and_is_kept(path, text):
    path.write_text(text)
    s = config.load()
    assert s["thresholds"] == config.DEFAULT_CURVE and s["failsafe_fan_pct"] == 60
    assert (path.parent / "settings.json.bad").read_text() == text
    assert json.loads(path.read_text())["hold_sec"] == config.DEFAULTS["hold_sec"]


def test_a_file_broken_while_running_is_replaced_by_the_settings_in_use(path):
    config.save({"hold_sec": 77, "gpu_fans_host": "/dev/gpu-fans"})
    path.write_text("{ not json")
    os.utime(path, (1, 1))                  # a different mtime, so it is read again
    s = config.load()
    assert s["hold_sec"] == 77 and s["gpu_fans_host"] == "/dev/gpu-fans"
    assert json.loads(path.read_text())["hold_sec"] == 77
    assert not (path.parent / "settings.json.bad").exists()


def test_numbers_that_are_not_finite_never_reach_the_loop(path):
    path.write_text('{"hold_sec": NaN, "quantize_pct": Infinity, "step_down_sec": 1e999, "poll_sec": -Infinity,'
                    ' "thresholds": [[NaN, 10], [70, 25], [78, 35], [84, 50], [90, 70], [96, 100]]}')
    s = config.load()
    assert s["hold_sec"] == config.DEFAULTS["hold_sec"] and s["quantize_pct"] == config.DEFAULTS["quantize_pct"]
    assert s["step_down_sec"] == 600 and s["poll_sec"] == 0.1          # clamped to the range
    assert s["thresholds"] == config.DEFAULT_CURVE
    for bad in ({"quantize_pct": float("inf")}, {"hold_sec": float("nan")}, {"hold_sec": "abc"},
                {"thresholds": [[60, float("nan")]] + config.DEFAULT_CURVE[1:]}):
        with pytest.raises(ValueError):
            config.save(bad)
    assert config.load() == s


def test_a_data_folder_that_cannot_be_written_does_not_stop_load(path, monkeypatch):
    def full(*a, **kw):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(config.os, "replace", full)
    s = config.load()                       # first start, no file, disk full
    assert s["failsafe_fan_pct"] == 60 and config.load() == s
    path.write_text('{"hold_sec": 3, "old_key": 1}')    # needs a rewrite, which fails
    assert config.load()["hold_sec"] == 3
    with pytest.raises(OSError):
        config.save({"hold_sec": 5})        # a save still says it failed


def test_a_settings_file_that_goes_away_comes_back_with_the_settings_in_use(path):
    config.save({"hold_sec": 77})
    path.unlink()
    assert config.load()["hold_sec"] == 77
    assert json.loads(path.read_text())["hold_sec"] == 77
