"""GET /metrics: Prometheus text format, open like the other reads."""
import os
import re
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("SETTINGS_PATH", os.path.join(tempfile.mkdtemp(), "settings.json"))
os.environ["FAN_BRIDGE_NO_LOOP"] = "1"

import app as fan_app  # noqa: E402
import metrics         # noqa: E402

STATE = {
    "last_poll_ts": 1700000000.5, "dry_run": False, "phase": "hold", "countdown_sec": 42, "busy": True,
    "argos": {"enabled": True, "ok": True, "models": [{"model": "qwen", "state": "ready"}], "inflight": 2},
    "gpus": [{"card": "card0", "pci": "0000:03:00.0", "edge_c": 61.0, "junction_c": 78.0, "memory_c": 80.0,
              "power_w": 212.5, "busy_pct": 97, "mclk_mhz": None}],
    "loaded_cards": ["card0"],
    "control_c": 91.0, "predicted_c": 92.4, "rate_c_per_s": 0.3,
    "target_pct": 45, "pending_pct": None, "floor_pct": 50, "baseline_pct": 22,
    "latency": {"pct": 50, "write_ms": 2, "detect_to_applied_ms": 910, "ts": 1700000000.0},
    "board": {"fans": [{"name": "System Fan #1 **", "pct": 51, "rpm": 2600, "mode": "fan-bridge", "owned": True},
                       {"name": "System Fan #2 *", "pct": 60, "rpm": 900, "mode": "board", "driven": True},
                       {"name": 'Odd "fan"', "pct": None, "rpm": None}],
              "floor_pct": 50, "ambient_c": 24.0, "ts": 1700000000.0, "error": None},
}

LINE = re.compile(r'^[a-z_]+(\{[a-z_]+="(?:[^"\\]|\\.)*"(,[a-z_]+="(?:[^"\\]|\\.)*")*\})? -?[0-9.e+-]+$')


def test_metrics_render_values_and_format():
    text = metrics.render(STATE)
    for line in text.splitlines():
        assert line.startswith("# HELP ") or line.startswith("# TYPE ") or LINE.match(line), line
    assert 'fanbridge_gpu_junction_celsius{card="card0",pci="0000:03:00.0"} 78' in text
    assert 'fanbridge_gpu_power_watts{card="card0",pci="0000:03:00.0"} 212.5' in text
    assert "fanbridge_target_fan_percent 45" in text
    assert "fanbridge_applied_fan_percent 50" in text
    assert "fanbridge_takeover 1" in text
    assert "fanbridge_busy 1" in text and "fanbridge_argos_inflight 2" in text and "fanbridge_argos_models_loaded 1" in text
    assert 'fanbridge_phase{phase="hold"} 1' in text and 'fanbridge_phase{phase="board"} 0' in text
    assert "fanbridge_fan_write_seconds 0.002" in text
    assert 'fanbridge_fan_percent{fan="System Fan #1 **",role="owned"} 51' in text
    assert 'fanbridge_fan_rpm{fan="System Fan #2 *",role="shared"} 900' in text
    assert 'fanbridge_fan_manual{fan="System Fan #1 **",role="owned"} 1' in text
    assert "ilo" not in text and "jbod" not in text
    # unknown values are left out, not sent as 0
    assert "fanbridge_pending_fan_percent" not in text
    assert "fanbridge_gpu_mclk_mhz" not in text
    assert 'fanbridge_fan_percent{fan="Odd' not in text   # pct None -> no sample
    assert 'fanbridge_fan_manual{fan="Odd \\"fan\\"",role="board"} 0' in text   # quotes escaped
    # one HELP/TYPE per metric
    assert text.count("# TYPE fanbridge_phase gauge") == 1


def test_metrics_before_the_first_readback():
    text = metrics.render({"phase": "starting", "gpus": []})
    assert "fanbridge_up 1" in text and "fanbridge_fan_rpm" not in text
    assert "fanbridge_takeover 0" in text


def test_metrics_endpoint_is_open_even_with_a_token(monkeypatch):
    monkeypatch.setattr(fan_app, "TOKEN", "s3cret")
    r = fan_app.app.test_client().get("/metrics")
    assert r.status_code == 200
    assert r.headers["Content-Type"].startswith("text/plain; version=0.0.4")
    assert b"fanbridge_up 1" in r.data


def test_metrics_assist_and_heat():
    text = metrics.render({**STATE, "gpu_fan_pct": 100, "assist_pct": 65, "assist_phase": "assist",
                           "heat": {"0000:03:00.0": {"level": 1, "name": "unpinned"}}})
    assert "fanbridge_gpu_fan_percent 100" in text and "fanbridge_assist_fan_percent 65" in text
    assert "fanbridge_assist_engaged 1" in text
    assert 'fanbridge_heat_ease_level{pci="0000:03:00.0"} 1' in text
    assert "fanbridge_assist" not in metrics.render({**STATE, "assist_phase": "off"})
