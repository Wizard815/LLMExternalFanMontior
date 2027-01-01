"""The rocm-smi fallback of ilo_fan.get_gpu_sensors."""
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ilo_fan  # noqa: E402


def _no_sysfs(monkeypatch):
    monkeypatch.setattr(ilo_fan, "get_gpu_sensors_sysfs", lambda: [])
    ilo_fan._smi.update(ts=None, cards=[])
    ilo_fan._said.clear()


def test_a_missing_rocm_smi_is_not_run_and_logged_on_every_poll(monkeypatch):
    _no_sysfs(monkeypatch)
    runs, lines = [], []

    def run(*a, **kw):
        runs.append(a)
        raise FileNotFoundError("rocm-smi")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(ilo_fan, "log", lines.append)
    for _ in range(50):                      # 5 s of polls
        assert ilo_fan.get_gpu_sensors() == []
    assert len(runs) == 1 and len(lines) == 1


def test_the_fallback_answer_is_reused_between_runs_and_sysfs_wins_when_back(monkeypatch):
    _no_sysfs(monkeypatch)
    out = '{"card1": {"Temperature (Sensor junction) (C)": "71.0", "Temperature (Sensor edge) (C)": "60.0"}}'
    runs = []

    def run(*a, **kw):
        runs.append(a)
        return subprocess.CompletedProcess(a, 0, stdout=out)

    monkeypatch.setattr(subprocess, "run", run)
    first = ilo_fan.get_gpu_sensors()
    assert first[0]["card"] == "card1" and first[0]["fan_curve_c"] == 71.0
    first[0]["fan_curve_c"] = 0              # a caller's change must not reach the next poll
    assert ilo_fan.get_gpu_sensors()[0]["fan_curve_c"] == 71.0 and len(runs) == 1
    ilo_fan._smi["ts"] -= 2                  # a second later it is read again
    ilo_fan.get_gpu_sensors()
    assert len(runs) == 2
    monkeypatch.setattr(ilo_fan, "get_gpu_sensors_sysfs", lambda: [{"card": "card1", "pci": "0000:88:00.0"}])
    assert ilo_fan.get_gpu_sensors()[0]["pci"] == "0000:88:00.0" and len(runs) == 2


def test_rocm_smi_output_that_is_not_an_object_is_no_cards(monkeypatch):
    _no_sysfs(monkeypatch)
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 0, stdout="[]"))
    assert ilo_fan.get_gpu_sensors() == []


def test_a_failing_ilo_patch_is_logged_once_a_minute(monkeypatch):
    lines = []
    ilo_fan._said.clear()
    monkeypatch.setattr(ilo_fan, "log", lines.append)
    ctl = ilo_fan.IloFanController(host="ilo.invalid", creds=ilo_fan.IloCreds("u", "p"))

    def boom(*a, **kw):
        raise ilo_fan.requests.ConnectionError("down")

    monkeypatch.setattr(ctl._session, "request", boom)
    monkeypatch.setattr(ilo_fan.requests, "Session", lambda: ctl._session)
    assert [ctl.set_fan_floor_pct(40) for _ in range(5)] == [False] * 5
    assert len(lines) == 1
