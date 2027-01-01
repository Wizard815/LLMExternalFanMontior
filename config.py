"""
Persisted settings for fan-bridge.

Settings live in a JSON file on a mounted volume (default /data/settings.json)
and are edited from the dashboard. The loop calls load() every cycle; the file
is only re-read when its mtime changes.

Every key has a schema entry (type + range). save() validates and clamps, so
neither the UI nor a hand-edited file can push nonsense into the loop.
"""

import copy
import json
import os
import threading

import assist

SETTINGS_PATH = os.environ.get("SETTINGS_PATH", "/data/settings.json")

CURVE_TEMP_MIN = 30
CURVE_TEMP_MAX = 110
CURVE_POINTS = 6

# Default curve on control temp (junction, or HBM + mem_offset_c).
# Below the first point the script has no opinion and the board runs the fans.
# A floor below what the board is already running does nothing. Tuned for codebox
# (MSI PRO B760-P, MI50 in a cramped case): the board idles System Fan #2/#4 at
# ~60%, and the MI50 heats ~1 C/s under load, so the curve is steep and early.
DEFAULT_CURVE = [[50, 60], [60, 70], [67, 80], [73, 90], [78, 100], [85, 100]]

# A preset is a named fan profile: these keys, applied together.
PRESET_KEYS = ("thresholds", "load_floor_pct", "predict_sec", "hold_sec", "step_down_pct", "step_down_sec")

# Built-ins (always available, can't be overwritten or deleted).
BUILTIN_PRESETS = {
    "Quiet": {
        "thresholds": [[55, 60], [65, 70], [72, 80], [78, 90], [83, 100], [88, 100]],
        "load_floor_pct": 70, "predict_sec": 3, "hold_sec": 30, "step_down_pct": 5, "step_down_sec": 10,
    },
    "Balanced": {
        "thresholds": DEFAULT_CURVE,
        "load_floor_pct": 80, "predict_sec": 4, "hold_sec": 60, "step_down_pct": 5, "step_down_sec": 15,
    },
    "Performance": {
        "thresholds": [[45, 65], [55, 75], [62, 85], [68, 95], [73, 100], [80, 100]],
        "load_floor_pct": 90, "predict_sec": 5, "hold_sec": 90, "step_down_pct": 5, "step_down_sec": 20,
    },
    "Max cooling": {
        "thresholds": [[40, 80], [48, 90], [55, 100], [65, 100], [75, 100], [85, 100]],
        "load_floor_pct": 100, "predict_sec": 5, "hold_sec": 180, "step_down_pct": 5, "step_down_sec": 30,
    },
}

DEFAULTS = {
    "thresholds": DEFAULT_CURVE,
    "predict_sec": 3,            # look ahead along a rising temperature this many seconds (0 = off)
    # The look-ahead may lift the curve by at most this much: an MI50 junction
    # jumps 10-15 C in a second when a request starts, and one spike (87 C
    # rising 6 C/s, read as 98 C) used to send the fans to 100%.
    "max_step_pct": 10,

    # Load trigger: power/busy jump the moment work starts, about a second
    # before junction spikes 20+ C. 0 floor = off.
    "load_power_w": 100,
    "load_busy_pct": 50,
    "load_floor_pct": 80,
    # Programs on the GPUs (KFD list): the GPU fan stays at gpu_proc_floor_pct
    # or more while one holds memory, and a new one counts as busy for
    # gpu_proc_boost_sec (slower step-down; it does not turn the load floor on).
    "gpu_proc_floor_pct": 35,
    "gpu_proc_boost_sec": 30,

    # Fast up, slow down. After the floor stops being needed it holds for
    # hold_sec, then drops step_down_pct every step_down_sec until it reaches
    # min_fan_pct (handed back to the board's own curve).
    "hold_sec": 60,
    "step_down_sec": 15,
    "step_down_pct": 5,
    "min_fan_pct": 0,
    # Once nothing is loaded (Argos says no model on these GPUs) hold is
    # skipped and the fans step down every idle_step_down_sec. While busy
    # (load, or a request in flight per Argos) steps come 3x slower.
    "idle_step_down_sec": 5,
    # Highest floor fan-monitor asks for (100 = no cap). Above
    # fan_cap_release_c (control temperature), in failsafe or with the sensors
    # lost the cap is lifted, and it stays lifted until the temperature has
    # been under the release point for hold_sec.
    "fan_cap_pct": 100,
    "fan_cap_release_c": 98,
    # What the board runs the driven fans at on its own. 0 = learn it from the readback.
    # A minimum at or below this changes nothing, so control is handed back
    # as soon as stepping down would go below it.
    "board_baseline_pct": 0,
    # Round the target UP to this many %, so the fans aren't rewritten for
    # every 1% wiggle.
    "quantize_pct": 5,

    "poll_sec": 0.1,             # a read of the MI50 takes ~1 ms, so 10x a second is cheap
    "fan_poll_sec": 2,           # how often to read actual fan speeds back from the board

    # HBM limit is ~94 C vs ~105 C junction, so HBM counts as this much hotter.
    # null = ignore HBM.
    "mem_offset_c": 11,
    "failsafe_fan_pct": 60,
    "failsafe_after_polls": 5,

    # GPU perf level on demand (perf.py). Off = always "high".
    "perf_control": False,
    "perf_idle_sec": 600,
    "perf_busy_pct": 20,
    "perf_power_w": 80,

    # Thermal guard (guard.py): restart/stop listed containers at a junction limit.
    "guard_enabled": False,
    "guard_rise_c": 3,           # fire early: this close under the limit and up this much in 1 s (0 = off)
    "guard_limit_c": 100,        # after the fans (and assist) and heat ease have had their go
    "guard_cooldown_sec": 60,
    "guard_action": "restart",   # "restart" or "stop"
    "guard_containers": [],      # container names, e.g. ["quartz", "llaminar", "maya"]
    "guard_memory_c": 93,        # HBM limit for the guard (MI50 HBM crit is 94)

    # Heat ease (heat.py): unpin clocks, then drop the top HBM state, on a card
    # the fans cannot keep cool; put back after heat_relax_sec cool under load.
    # "Can't keep cool" = every fan fan-monitor drives is already at 100%.
    "heat_enabled": True,
    "heat_junction_c": 97,
    "heat_memory_c": 90,
    "heat_hard_junction_c": 102,
    "heat_hard_memory_c": 92,
    "heat_after_sec": 8,
    "heat_relax_junction_c": 88,
    "heat_relax_memory_c": 84,
    "heat_relax_sec": 120,
    # Core clock steps (junction only, whatever the fans do): from heat_core_c
    # drop one top core state every heat_core_step_sec, up to
    # heat_core_max_steps of them. 0 = off.
    "heat_core_c": 93,
    "heat_core_step_sec": 2,
    "heat_core_max_steps": 6,

    # Evidence (evidence.py): sensor/fan/Argos snapshots and the event log on
    # /data, fsynced, so they survive a crash or reboot.
    "evidence_enabled": True,
    "evidence_sec": 2,
    "evidence_keep_days": 30,

    # Optional: watch Argos (models.py) for models loading, running and
    # unloading, and requests in flight. Empty URL = off. The API key, if
    # Argos needs one, goes in the ARGOS_API_KEY env var. argos_models: comma
    # list of model-name fragments that run on this GPU (empty = all).
    # argos_cards: which of Argos's cards are this machine's MI50
    # ("0=card2", or just "0"). Empty = every card on this machine.
    "argos_url": "",
    "argos_models": "",
    "argos_cards": "",
    "argos_poll_sec": 0.5,

    "paused": False,
    "presets": {},               # user presets: name -> {PRESET_KEYS}
}

DEFAULTS.update(assist.DEFAULTS)   # system fan assist (assist.py)

# key -> (type, min, max). None bounds = unbounded.
SCHEMA = {
    **assist.SCHEMA,
    "load_power_w": (float, 0, 400),
    "load_busy_pct": (float, 0, 100),
    "load_floor_pct": (int, 0, 100),
    "gpu_proc_floor_pct": (int, 0, 100),
    "gpu_proc_boost_sec": (float, 0, 600),
    "hold_sec": (float, 0, 3600),
    "step_down_sec": (float, 1, 600),
    "step_down_pct": (int, 1, 100),
    "min_fan_pct": (int, 0, 100),
    "quantize_pct": (int, 1, 25),
    "poll_sec": (float, 0.1, 30),
    "max_step_pct": (int, 5, 50),
    "idle_step_down_sec": (float, 1, 600),
    "fan_cap_pct": (int, 20, 100),
    "fan_cap_release_c": (float, 85, 105),
    "argos_url": (str, None, 200),
    "argos_models": (str, None, 500),
    "argos_cards": (str, None, 200),
    "argos_poll_sec": (float, 0.25, 60),
    "predict_sec": (float, 0, 15),
    "board_baseline_pct": (int, 0, 100),
    "fan_poll_sec": (float, 1, 120),
    "mem_offset_c": (float, 0, 40),     # also accepts None
    "failsafe_fan_pct": (int, 20, 100),
    "failsafe_after_polls": (int, 1, 60),
    "perf_control": (bool, None, None),
    "perf_idle_sec": (float, 0, 86400),
    "perf_busy_pct": (float, 0, 100),
    "perf_power_w": (float, 0, 400),
    "guard_enabled": (bool, None, None),
    "guard_limit_c": (float, 60, 110),
    "guard_rise_c": (float, 0, 10),
    "guard_cooldown_sec": (float, 10, 3600),
    "guard_memory_c": (float, 60, 110),
    "heat_enabled": (bool, None, None),
    "heat_junction_c": (float, 70, 110),
    "heat_memory_c": (float, 60, 100),
    "heat_hard_junction_c": (float, 70, 110),
    "heat_hard_memory_c": (float, 60, 100),
    "heat_after_sec": (float, 1, 120),
    "heat_relax_junction_c": (float, 50, 105),
    "heat_relax_memory_c": (float, 50, 100),
    "heat_relax_sec": (float, 10, 3600),
    "heat_core_c": (float, 0, 105),
    "heat_core_step_sec": (float, 0.5, 30),
    "heat_core_max_steps": (int, 1, 8),
    "evidence_enabled": (bool, None, None),
    "evidence_sec": (float, 0.5, 60),
    "evidence_keep_days": (int, 1, 365),
    "paused": (bool, None, None),
}

GUARD_ACTIONS = ("restart", "stop")


def _special(key, value):
    """Keys that are not plain numbers/bools. Returns (handled, value)."""
    if key == "guard_containers":
        import guard
        return True, guard.clean_names(value)
    if key == "guard_action":
        v = str(value).strip().lower()
        if v not in GUARD_ACTIONS:
            raise ValueError(f"guard_action must be one of {GUARD_ACTIONS}")
        return True, v
    return False, None

# Keys from the old trigger/cooldown/held model. Dropped on load.
_OBSOLETE = {"target_max_c", "max_fan_pct", "hysteresis_c", "cooldown_sec", "release_sec",
             "idle_poll_sec", "active_poll_sec", "target_fan_ids", "thresholds_customized"}

_lock = threading.Lock()
_cache = {"mtime": None, "data": None}


def clean_curve(points) -> list:
    """Validate a curve: CURVE_POINTS [temp, pct] pairs, temps strictly
    increasing (>= 1 C apart) inside the window, pct 0-100 and non-decreasing."""
    if not isinstance(points, list) or len(points) != CURVE_POINTS:
        raise ValueError(f"curve must be {CURVE_POINTS} [temp, pct] points")
    out, prev_t, prev_p = [], CURVE_TEMP_MIN - 1, 0
    for pt in points:
        t, p = float(pt[0]), int(round(float(pt[1])))
        t = max(CURVE_TEMP_MIN, min(CURVE_TEMP_MAX, t))
        t = max(t, prev_t + 1)
        p = max(prev_p, min(100, max(0, p)))
        out.append([round(t, 1), p])
        prev_t, prev_p = t, p
    if out[-1][0] > CURVE_TEMP_MAX:
        raise ValueError("curve points too close to the top of the range")
    return out


def _coerce(key, value):
    typ, lo, hi = SCHEMA[key]
    if key == "mem_offset_c" and value in (None, "", "null"):
        return None
    if typ is str:
        v = str(value if value is not None else "").strip()
        if "\n" in v or "\r" in v:
            raise ValueError(f"{key} must be one line")
        if isinstance(lo, tuple):          # choices
            if v not in lo:
                raise ValueError(f"{key} must be one of {', '.join(lo)}")
            return v
        return v[:hi] if hi else v
    if typ is bool:
        if isinstance(value, str):
            return value.lower() in ("1", "true", "on", "yes")
        return bool(value)
    v = typ(float(value))
    if lo is not None:
        v = max(lo, v)
    if hi is not None:
        v = min(hi, v)
    return v


# Setting names from the iLO version of fan-bridge, read under their new names.
_RENAMED = {"ilo_baseline_pct": "board_baseline_pct", "ilo_poll_sec": "fan_poll_sec"}


def _normalize(data: dict) -> dict:
    out = copy.deepcopy(DEFAULTS)
    data = {_RENAMED.get(k, k): v for k, v in data.items()}
    for k, v in data.items():
        if k in _OBSOLETE:
            continue
        if k in ("thresholds", "system_thresholds"):
            try:
                out[k] = clean_curve(v)
            except (ValueError, TypeError, IndexError):
                pass  # old 7-point curve or garbage -> default curve
        elif k == "presets" and isinstance(v, dict):
            out[k] = {}
            for name, p in v.items():
                try:
                    out[k][str(name)[:40]] = _clean_preset(p)
                except (ValueError, TypeError, IndexError, KeyError, AttributeError):
                    pass
        elif k in ("guard_containers", "guard_action"):
            try:
                out[k] = _special(k, v)[1]
            except (ValueError, TypeError):
                pass
        elif k in SCHEMA:
            try:
                out[k] = _coerce(k, v)
            except (ValueError, TypeError):
                pass
    return out


def _fix_order(d: dict) -> dict:
    """Assist temperatures in order: release < start < full."""
    if d["assist_full_c"] <= d["assist_start_c"]:
        d["assist_full_c"] = d["assist_start_c"] + 1
    if d["assist_release_c"] >= d["assist_start_c"]:
        d["assist_release_c"] = d["assist_start_c"] - 1
    return d


def _clean_preset(p: dict) -> dict:
    out = {"thresholds": clean_curve(p["thresholds"])}
    for k in PRESET_KEYS[1:]:
        out[k] = _coerce(k, p.get(k, DEFAULTS[k]))
    return out


def all_presets(settings: dict) -> dict:
    return {**BUILTIN_PRESETS, **settings.get("presets", {})}


def active_preset(settings: dict):
    """Name of the preset the current settings match, or None (custom)."""
    for name, p in all_presets(settings).items():
        if all(settings.get(k) == p[k] for k in PRESET_KEYS):
            return name
    return None


def _write(data: dict) -> None:
    os.makedirs(os.path.dirname(SETTINGS_PATH) or ".", exist_ok=True)
    tmp = SETTINGS_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, SETTINGS_PATH)  # atomic: the loop never reads a half-written file
    _cache["mtime"] = os.path.getmtime(SETTINGS_PATH)
    _cache["data"] = data


def _load_locked() -> dict:
    try:
        mtime = os.path.getmtime(SETTINGS_PATH)
    except OSError:
        _write(copy.deepcopy(DEFAULTS))
        return _cache["data"]
    if mtime == _cache["mtime"] and _cache["data"] is not None:
        return _cache["data"]
    try:
        with open(SETTINGS_PATH) as f:
            raw = json.load(f)
    except (OSError, json.JSONDecodeError):
        raw = _cache["data"] or {}
    data = _fix_order(_normalize(raw))
    if data != raw:
        _write(data)
    else:
        _cache["mtime"], _cache["data"] = mtime, data
    return data


def load() -> dict:
    """Current settings (a copy; safe to mutate)."""
    with _lock:
        return copy.deepcopy(_load_locked())


def save(partial: dict) -> dict:
    """Validate and merge partial into the stored settings. Unknown keys are
    ignored. Raises ValueError for a bad curve."""
    with _lock:
        current = copy.deepcopy(_load_locked())
        for k, v in partial.items():
            if k in ("thresholds", "system_thresholds"):
                current[k] = clean_curve(v)
            elif k in ("guard_containers", "guard_action"):
                current[k] = _special(k, v)[1]
            elif k in SCHEMA:
                current[k] = _coerce(k, v)
        _fix_order(current)
        _write(current)
        return copy.deepcopy(current)


def apply_preset(name: str) -> dict:
    with _lock:
        current = copy.deepcopy(_load_locked())
        p = all_presets(current).get(name)
        if p is None:
            raise ValueError(f"no preset named {name!r}")
        current.update(copy.deepcopy(p))
        _write(current)
        return copy.deepcopy(current)


def save_preset(name: str) -> dict:
    """Save the current curve and timing as a named preset (overwrites a user preset of that name)."""
    name = (name or "").strip()[:40]
    if not name:
        raise ValueError("preset needs a name")
    if name in BUILTIN_PRESETS:
        raise ValueError(f"{name!r} is a built-in preset; pick another name")
    with _lock:
        current = copy.deepcopy(_load_locked())
        current["presets"] = {**current.get("presets", {}), name: {k: copy.deepcopy(current[k]) for k in PRESET_KEYS}}
        _write(current)
        return copy.deepcopy(current)


def delete_preset(name: str) -> dict:
    if name in BUILTIN_PRESETS:
        raise ValueError("built-in presets can't be deleted")
    with _lock:
        current = copy.deepcopy(_load_locked())
        if name not in current.get("presets", {}):
            raise ValueError(f"no preset named {name!r}")
        current["presets"] = {k: v for k, v in current["presets"].items() if k != name}
        _write(current)
        return copy.deepcopy(current)
