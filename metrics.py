"""
Prometheus text exposition (format 0.0.4) for GET /metrics, written by hand
so the image needs no new package. render() is pure: it takes the same
snapshots /api/state returns, so it is unit-tested in tests/test_metrics.py.

Temperatures are Celsius, power watts, times seconds, fan duty percent and
fan speed rpm (from the board's fan chip). A value that is unknown (no
sensor, no fan readback yet) is left out rather than sent as 0.
"""

import math

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

PHASES = ("starting", "board", "boost", "hold", "ramp", "failsafe", "paused")
# fan-monitor holds a floor above what the board does on its own in these phases.
TAKEOVER_PHASES = ("boost", "hold", "ramp", "failsafe")


def _esc(v) -> str:
    return str(v).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _num(v):
    if isinstance(v, bool):
        return 1.0 if v else 0.0
    if isinstance(v, (int, float)) and math.isfinite(v):
        return float(v)
    return None


class _Out:
    def __init__(self):
        self.lines = []
        self._seen = set()

    def add(self, name, help_, kind, value, labels=None):
        v = _num(value)
        if v is None:
            return
        if name not in self._seen:
            self._seen.add(name)
            self.lines.append(f"# HELP {name} {help_}")
            self.lines.append(f"# TYPE {name} {kind}")
        lab = ""
        if labels:
            lab = "{" + ",".join(f'{k}="{_esc(val)}"' for k, val in labels.items()) + "}"
        self.lines.append(f"{name}{lab} {int(v) if v.is_integer() and abs(v) < 1e15 else repr(v)}")

    def text(self) -> str:
        return "\n".join(self.lines) + "\n"


def render(st: dict) -> str:
    """st = loop.get_state_snapshot()."""
    o = _Out()
    g_ = "gauge"
    o.add("fanbridge_up", "1 while fan-bridge answers.", g_, 1)
    o.add("fanbridge_last_poll_timestamp_seconds", "Unix time of the last GPU sensor poll.", g_, st.get("last_poll_ts"))
    o.add("fanbridge_dry_run", "1 when the fan chip isn't writable and nothing is sent.", g_, bool(st.get("dry_run")))

    for g in st.get("gpus") or []:
        lab = {"card": g.get("card") or "", "pci": g.get("pci") or ""}
        o.add("fanbridge_gpu_edge_celsius", "GPU edge temperature.", g_, g.get("edge_c"), lab)
        o.add("fanbridge_gpu_junction_celsius", "GPU junction (hotspot) temperature.", g_, g.get("junction_c"), lab)
        o.add("fanbridge_gpu_hbm_celsius", "GPU HBM (memory) temperature.", g_, g.get("memory_c"), lab)
        o.add("fanbridge_gpu_power_watts", "GPU power draw.", g_, g.get("power_w"), lab)
        o.add("fanbridge_gpu_busy_percent", "GPU busy percent.", g_, g.get("busy_pct"), lab)
        o.add("fanbridge_gpu_mclk_mhz", "GPU memory clock.", g_, g.get("mclk_mhz"), lab)
        o.add("fanbridge_gpu_loaded", "1 while this GPU counts as under load.", g_,
              (g.get("card") in (st.get("loaded_cards") or [])), lab)

    o.add("fanbridge_control_celsius", "Temperature the curve runs on (hottest of junction and HBM + offset).", g_,
          st.get("control_c"))
    o.add("fanbridge_predicted_celsius", "Control temperature looked ahead along the trend.", g_, st.get("predicted_c"))
    o.add("fanbridge_control_rate_celsius_per_second", "Rise rate of the control temperature.", g_, st.get("rate_c_per_s"))
    o.add("fanbridge_target_fan_percent", "Fan floor fan-monitor asks for this cycle.", g_, st.get("target_pct"))
    o.add("fanbridge_busy", "1 while the GPUs (or Argos) say work is on.", g_, bool(st.get("busy")))
    a = st.get("argos") or {}
    if a.get("enabled"):
        o.add("fanbridge_argos_up", "1 while Argos answers.", g_, bool(a.get("ok")))
        if a.get("ok"):
            o.add("fanbridge_argos_models_loaded", "Models Argos has loaded on these GPUs.", g_, len(a.get("models") or []))
            o.add("fanbridge_argos_inflight", "Requests in flight to those models.", g_, a.get("inflight"))
    o.add("fanbridge_pending_fan_percent", "Fan floor being written, not yet confirmed.", g_, st.get("pending_pct"))
    o.add("fanbridge_applied_fan_percent", "Fan floor written to the fan chip.", g_, st.get("floor_pct"))
    o.add("fanbridge_baseline_fan_percent", "What the board runs the shared fans at on its own.", g_,
          st.get("baseline_pct"))

    o.add("fanbridge_gpu_fan_percent", "GPU (owned) fan floor.", g_, st.get("gpu_fan_pct"))
    if st.get("assist_phase") not in (None, "off"):
        o.add("fanbridge_assist_fan_percent", "System fan floor from assist (0 = with the board).", g_,
              st.get("assist_pct"))
        o.add("fanbridge_assist_engaged", "1 while the system fans are assisting.", g_, bool(st.get("assist_pct")))
    for pci, h in (st.get("heat") or {}).items():
        o.add("fanbridge_heat_ease_level", "Heat ease level (0 normal, 1 unpinned, 2 no top HBM state).", g_,
              h.get("level"), {"pci": pci})

    phase = st.get("phase")
    for p in PHASES:
        o.add("fanbridge_phase", "1 for the current control phase.", g_, p == phase, {"phase": p})
    o.add("fanbridge_takeover", "1 while fan-monitor holds a floor above the board's own speed.", g_,
          phase in TAKEOVER_PHASES)
    o.add("fanbridge_countdown_seconds", "Hold: until the first step down; ramp: until the next step.", g_,
          st.get("countdown_sec"))

    lat = st.get("latency") or {}
    if lat.get("write_ms") is not None:
        o.add("fanbridge_fan_write_seconds", "Duration of the last fan-floor raise write.", g_, lat["write_ms"] / 1000)
    if lat.get("detect_to_applied_ms") is not None:
        o.add("fanbridge_detect_to_applied_seconds", "From detecting the last raise to the fans being set.", g_,
              lat["detect_to_applied_ms"] / 1000)

    b = st.get("board") or {}
    o.add("fanbridge_board_floor_percent", "Fan floor as read back from the fan chip.", g_, b.get("floor_pct"))
    o.add("fanbridge_board_ambient_celsius", "Board ambient temperature.", g_, b.get("ambient_c"))
    o.add("fanbridge_board_readback_timestamp_seconds", "Unix time of the last fan readback.", g_, b.get("ts"))
    o.add("fanbridge_board_readback_ok", "0 when the last fan readback failed.", g_,
          not b.get("error") if b.get("ts") or b.get("error") else None)
    for f in b.get("fans") or []:
        lab = {"fan": f.get("name") or "Fan", "role": "owned" if f.get("owned") else ("shared" if f.get("driven") else "board")}
        o.add("fanbridge_fan_percent", "Fan PWM duty.", g_, f.get("pct"), lab)
        o.add("fanbridge_fan_rpm", "Fan speed.", g_, f.get("rpm"), lab)
        o.add("fanbridge_fan_manual", "1 while fan-monitor drives this fan (manual mode).", g_,
              f.get("mode") == "fan-bridge", lab)
    return o.text()
