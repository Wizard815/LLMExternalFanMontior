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
import gpufans
import nvcool

SETTINGS_PATH = os.environ.get("SETTINGS_PATH", "/data/settings.json")

CURVE_TEMP_MIN = 30
CURVE_TEMP_MAX = 110
CURVE_POINTS = 6

# GPU temperature targets (Celsius). fan-bridge holds the hottest sensor at or
# under its target with the least fan it can: it only raises the iLO fan
# minimum once a GPU goes over target, and lowers it again once there is room.
# MI50 junction throttles around 100-105 C and HBM2 is rated to ~95 C, so
# 85 C on both still leaves 10+ C of room. A card's own crit limit (sysfs
# temp*_crit) always caps the target at crit - CRIT_MARGIN_C.
# Curve mode (control_mode = "curve"): fan minimum straight from the hottest
# of junction and HBM + mem_offset_c, the way fan-bridge worked before the
# targets. Your saved curve is kept.
DEFAULT_CURVE = [[60, 15], [70, 25], [78, 35], [84, 50], [90, 70], [96, 100]]
CONTROL_MODES = ("curve",)   # targets mode was removed; old settings fall back to curve

DEFAULT_TARGET_C = 85
DEFAULT_HBM_TARGET_C = 85
CRIT_MARGIN_C = 5

# JBOD drive-bay fans (ESP32, see jbod.py). Drive temps, not GPU temps: HDDs
# are happiest under ~40 C and most are rated to 55-60 C.
DEFAULT_JBOD_CURVE = [[30, 25], [35, 30], [38, 40], [41, 55], [45, 80], [48, 100]]

# A preset is a named fan profile: these keys, applied together.
PRESET_KEYS = ("thresholds", "target_c", "hbm_target_c", "deadband_c", "busy_floor_pct",
               "predict_sec", "hold_sec", "step_down_pct", "step_down_sec")

# Built-ins (always available, can't be overwritten or deleted).
BUILTIN_PRESETS = {
    "Quiet": {
        "thresholds": [[66, 15], [75, 22], [82, 30], [88, 45], [93, 65], [98, 100]],
        "target_c": 90, "hbm_target_c": 88, "deadband_c": 6, "busy_floor_pct": 0,
        "predict_sec": 2, "hold_sec": 30, "step_down_pct": 5, "step_down_sec": 15,
    },
    "Balanced": {
        "thresholds": DEFAULT_CURVE,
        "target_c": DEFAULT_TARGET_C, "hbm_target_c": DEFAULT_HBM_TARGET_C, "deadband_c": 5, "busy_floor_pct": 0,
        "predict_sec": 3, "hold_sec": 45, "step_down_pct": 5, "step_down_sec": 20,
    },
    "Performance": {
        "thresholds": [[55, 20], [65, 30], [72, 40], [80, 55], [87, 75], [93, 100]],
        "target_c": 78, "hbm_target_c": 80, "deadband_c": 5, "busy_floor_pct": 30,
        "predict_sec": 4, "hold_sec": 90, "step_down_pct": 5, "step_down_sec": 20,
    },
    "Max cooling": {
        "thresholds": [[45, 40], [55, 50], [65, 60], [75, 75], [83, 90], [88, 100]],
        "target_c": 70, "hbm_target_c": 72, "deadband_c": 4, "busy_floor_pct": 60,
        "predict_sec": 5, "hold_sec": 180, "step_down_pct": 5, "step_down_sec": 30,
    },
}

DEFAULTS = {
    # "targets": hold the GPUs at target_c / hbm_target_c with the least fan.
    # "curve": fan minimum from the curve (thresholds), as before.
    "control_mode": "curve",
    "thresholds": DEFAULT_CURVE,
    "mem_offset_c": 11,          # curve mode: HBM counts as this much hotter

    # Targets: the hottest junction and the hottest HBM are each held at or
    # under these. Over target -> the fan minimum goes up; more than
    # deadband_c under it (and not heating up) -> it comes back down.
    "target_c": DEFAULT_TARGET_C,
    "hbm_target_c": DEFAULT_HBM_TARGET_C,
    "deadband_c": 5,
    # This far over a target the fans go straight to 100 %.
    "emergency_over_c": 8,
    # Going up: every raise_every_sec while over target, add raise_pct_per_c
    # for each degree over (at least quantize_pct, at most 25 %). The first
    # raise starts from what iLO is already running, so taking over never
    # dips or stalls.
    "raise_every_sec": 5,
    # Approach: from approach_c under the target the fan minimum follows a
    # line from what iLO runs on its own up to approach_pct at the target, so
    # the fans come up with the heat. 0 = off (nothing until the target).
    "approach_c": 20,
    "approach_pct": 45,
    # Biggest single change on the way up (emergency aside).
    "max_step_pct": 10,
    "raise_pct_per_c": 2.5,
    "predict_sec": 3,            # look ahead along a rising temperature this many seconds (0 = off)

    # Coming down: once there is room, hold for hold_sec, then drop
    # step_down_pct every step_down_sec. While the GPUs are busy the steps
    # come 3x slower (no sawtooth mid-answer); once they are idle (no model
    # loaded per Argos, or no load locally) hold is skipped and steps come
    # every idle_step_down_sec. As soon as the next step would be at or
    # below what iLO runs on its own, control goes back to iLO.
    "hold_sec": 45,
    "step_down_sec": 20,
    "step_down_pct": 5,
    "idle_step_down_sec": 5,
    # Under bursty work (a chat, an agent loop) a speed that turned out too
    # low is remembered, and the fans don't step below it again until the
    # GPUs have had no work this long (or Argos says nothing is loaded).
    # With no work and the GPUs 2 x deadband_c under target, steps come every
    # idle_step_down_sec too.
    "remember_sec": 60,

    # Busy = a GPU at or above these (read every poll from sysfs), or a
    # request in flight / a model loading per Argos. Optional minimum while
    # busy, to spin the fans up before the heat arrives (0 = off: quietest).
    "load_power_w": 100,
    "load_busy_pct": 50,
    "busy_floor_pct": 0,
    # Programs on the GPUs (KFD list): the duct fans stay at gpu_proc_floor_pct
    # or more while one holds memory, and a new one counts as busy for
    # gpu_proc_boost_sec, so the fans move before the heat.
    "gpu_proc_floor_pct": 35,
    "gpu_proc_boost_sec": 30,

    "min_fan_pct": 0,
    # Highest minimum fan-bridge asks iLO for (100 = no cap). Above
    # fan_cap_release_c (control temperature), in an emergency or with the
    # sensors lost the cap is lifted: a quiet box is not worth a cooked card.
    "fan_cap_pct": 100,
    "fan_cap_release_c": 98,
    # What iLO runs the fans at on its own. 0 = learn it from the readback.
    "ilo_baseline_pct": 0,
    # Round the minimum UP to this many %, so the floor isn't re-PATCHed for
    # every 1% wiggle (iLO PATCHes take ~0.5-2 s each).
    "quantize_pct": 5,

    # Optional: watch Argos (or llama-swap) for models loading, running and
    # unloading, and requests in flight. Empty URL = off. The API key, if
    # Argos needs one, goes in the ARGOS_API_KEY env var. argos_models: comma
    # list of model-name fragments that run on these GPUs (empty = all).
    "argos_url": "",
    "argos_models": "",
    # Which of Argos's pool cards are these MI50s: "0=card1, 1=card2" (Argos id
    # = this container's sysfs card), or just "0,1". Empty = every card on
    # this machine. Only used when Argos's VRAM pool is on.
    "argos_cards": "",
    "argos_poll_sec": 0.5,

    "poll_sec": 0.1,             # a read of both MI50s takes ~2 ms, so 10x a second is cheap
    "ilo_poll_sec": 5,           # how often to read actual fan speeds back from iLO

    "failsafe_fan_pct": 60,
    "failsafe_after_polls": 5,

    # GPU perf level on demand (perf.py). Off = always "high".
    "perf_control": False,
    "perf_idle_sec": 600,
    "perf_busy_pct": 20,
    "perf_power_w": 80,

    # Thermal guard (guard.py): the last line behind the fans. At guard_limit_c
    # junction it restarts/stops the listed containers once per overheat.
    "guard_enabled": False,
    "guard_rise_c": 3,           # fire early: this close under the limit and up this much in 1 s (0 = off)
    "guard_limit_c": 100,        # after the fans (and assist) and heat ease have had their go
    "guard_cooldown_sec": 60,
    "guard_action": "restart",   # "restart" or "stop"
    "guard_containers": [],      # container names, e.g. ["quartz", "llaminar", "maya"]
    "guard_memory_c": 93,        # HBM limit for the guard (MI50 HBM crit is 94)

    # Heat ease (heat.py): unpin clocks, then drop the HBM overclock, on a card
    # the fans cannot keep cool; put back after heat_relax_sec cool under load.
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

    "paused": False,
    "temp_unit": "F",            # dashboard display only; everything inside stays Celsius
    "presets": {},               # user presets: name -> {PRESET_KEYS}

    # JBOD fans on an ESP32 (jbod.py, esp32/jbod_fans). These fans are the
    # drives' only cooling, so they never go below jbod_min_pct.
    "jbod_enabled": False,
    "jbod_host": "jbod-fans.local",   # ESP32 address
    "jbod_source": "unraid",          # unraid (disks.ini) | smartctl
    "jbod_disks": "",                 # comma list of names/devices/serials; empty = auto
    "jbod_curve": DEFAULT_JBOD_CURVE,
    "jbod_min_pct": 25,
    "jbod_failsafe_pct": 80,          # ESP32 uses this when it stops hearing from us
    "jbod_hold_sec": 120,
    "jbod_step_down_pct": 5,
    "jbod_step_down_sec": 30,
    "jbod_poll_sec": 5,
}

DEFAULTS.update(assist.DEFAULTS)    # fan tiers (assist.py)
DEFAULTS.update(gpufans.DEFAULTS)   # GPU fans on an ESP32 (gpufans.py)
DEFAULTS.update(nvcool.DEFAULTS)    # NVIDIA cards cooled by the chassis fans (nvcool.py)

# key -> (type, min, max). None bounds = unbounded.
SCHEMA = {
    **assist.SCHEMA,
    **gpufans.SCHEMA,
    **nvcool.SCHEMA,
    "mem_offset_c": (float, 0, 40),
    "target_c": (float, 60, 95),
    "hbm_target_c": (float, 60, 92),
    "deadband_c": (float, 1, 20),
    "emergency_over_c": (float, 3, 20),
    "approach_c": (float, 0, 40),
    "approach_pct": (int, 0, 100),
    "max_step_pct": (int, 5, 50),
    "fan_cap_pct": (int, 20, 100),
    "fan_cap_release_c": (float, 85, 105),
    "raise_every_sec": (float, 1, 60),
    "raise_pct_per_c": (float, 0.5, 10),
    "idle_step_down_sec": (float, 1, 600),
    "remember_sec": (float, 0, 3600),
    "busy_floor_pct": (int, 0, 100),
    "gpu_proc_floor_pct": (int, 0, 100),
    "gpu_proc_boost_sec": (float, 0, 600),
    "argos_url": (str, None, 200),
    "argos_models": (str, None, 500),
    "argos_cards": (str, None, 200),
    "argos_poll_sec": (float, 0.25, 60),
    "load_power_w": (float, 0, 400),
    "load_busy_pct": (float, 0, 100),
    "hold_sec": (float, 0, 3600),
    "step_down_sec": (float, 1, 600),
    "step_down_pct": (int, 1, 100),
    "min_fan_pct": (int, 0, 100),
    "quantize_pct": (int, 1, 25),
    "poll_sec": (float, 0.1, 30),
    "predict_sec": (float, 0, 15),
    "ilo_baseline_pct": (int, 0, 100),
    "ilo_poll_sec": (float, 2, 120),
    "failsafe_fan_pct": (int, 20, 100),
    "failsafe_after_polls": (int, 1, 60),
    "perf_control": (bool, None, None),
    "perf_idle_sec": (float, 0, 86400),
    "perf_busy_pct": (float, 0, 100),
    "perf_power_w": (float, 0, 400),
    "guard_enabled": (bool, None, None),
    "guard_limit_c": (float, 80, 110),      # not lower: the guard stops containers, and 60 C is a normal load
    "guard_rise_c": (float, 0, 10),
    "guard_memory_c": (float, 80, 110),
    "guard_cooldown_sec": (float, 10, 3600),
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
    "temp_unit": (str, ("F", "C"), None),
    "jbod_enabled": (bool, None, None),
    "jbod_host": (str, None, 120),
    "jbod_source": (str, ("unraid", "smartctl"), None),
    "jbod_disks": (str, None, 500),
    "jbod_min_pct": (int, 20, 100),
    "jbod_failsafe_pct": (int, 30, 100),
    "jbod_hold_sec": (float, 0, 3600),
    "jbod_step_down_pct": (int, 1, 50),
    "jbod_step_down_sec": (float, 5, 600),
    "jbod_poll_sec": (float, 2, 60),
}

CURVE_KEYS = ("jbod_curve", "thresholds", "system_thresholds")
GUARD_ACTIONS = ("restart", "stop")


def _special(key, value):
    """guard_containers (list of names) and guard_action (choice)."""
    if key == "control_mode":
        return "curve"
    if key == "guard_containers":
        import guard
        return guard.clean_names(value)
    v = str(value).strip().lower()
    if v not in GUARD_ACTIONS:
        raise ValueError(f"guard_action must be one of {GUARD_ACTIONS}")
    return v


SPECIAL_KEYS = ("guard_containers", "guard_action", "control_mode")

# Keys from the old trigger/cooldown/held model. Dropped on load.
# load_floor_pct became busy_floor_pct in the 2026-12 overhaul; presets saved
# in the old curve shape are dropped (the curve itself is kept for curve mode).
_OBSOLETE = {"target_max_c", "max_fan_pct", "hysteresis_c", "cooldown_sec", "release_sec",
             "idle_poll_sec", "active_poll_sec", "target_fan_ids", "thresholds_customized",
             "load_floor_pct"}

_lock = threading.Lock()
_cache = {"mtime": None, "data": None}


def clean_curve(points) -> list:
    """Validate a curve: CURVE_POINTS [temp, pct] pairs, temps strictly
    increasing (>= 1 C apart) inside the window, pct 0-100 and non-decreasing."""
    if not isinstance(points, list) or len(points) != CURVE_POINTS:
        raise ValueError(f"curve must be {CURVE_POINTS} [temp, pct] points")
    out, prev_t, prev_p = [], CURVE_TEMP_MIN - 1, 0
    for pt in points:
        t, p = float(pt[0]), float(pt[1])
        if t != t or p != p or abs(p) == float("inf"):
            raise ValueError("curve points must be numbers")
        p = int(round(p))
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
    if typ is str:
        v = str(value if value is not None else "").strip()
        if isinstance(lo, tuple):          # choices
            if v not in lo:
                raise ValueError(f"{key} must be one of {', '.join(lo)}")
            return v
        return v[:hi] if hi else v
    if typ is bool:
        if isinstance(value, str):
            return value.lower() in ("1", "true", "on", "yes")
        return bool(value)
    try:
        v = float(value)
        if v != v:                         # NaN gets past max() and min()
            raise ValueError
        v = typ(v)
    except OverflowError:                  # int(inf), from 1e999 or Infinity in the JSON
        raise ValueError(f"{key} must be a finite number") from None
    except ValueError:
        raise ValueError(f"{key} must be a number") from None
    if lo is not None:
        v = max(lo, v)
    if hi is not None:
        v = min(hi, v)
    return v


def _normalize(data: dict) -> dict:
    out = copy.deepcopy(DEFAULTS)
    for k, v in data.items():
        if k in _OBSOLETE:
            continue
        if k in CURVE_KEYS:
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
        elif k in SPECIAL_KEYS:
            try:
                out[k] = _special(k, v)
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
    gpufans.fix_order(d)
    d["nv_full_c"] = max(d["nv_full_c"], d["nv_start_c"] + 1)
    return d


def _clean_preset(p: dict) -> dict:
    """Missing keys take the defaults, so presets saved by older versions
    (curve only, or targets only) still load."""
    out = {"thresholds": clean_curve(p.get("thresholds", DEFAULT_CURVE))}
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
        f.flush()
        os.fsync(f.fileno())        # or a power cut can leave an empty file behind the rename
    os.replace(tmp, SETTINGS_PATH)  # atomic: the loop never reads a half-written file
    _cache["mtime"] = os.path.getmtime(SETTINGS_PATH)
    _cache["data"] = data


def _keep(data: dict, mtime) -> None:
    """Write data back if we can; if /data is full or read-only, carry on with
    it in memory. Every thread calls load() each cycle: an exception here would
    stop the fan loop over a file it does not need right now."""
    try:
        _write(data)
    except OSError as e:
        _cache["mtime"], _cache["data"] = mtime, data
        if not _cache.get("warned"):
            _cache["warned"] = True
            print(f"[fan-bridge] settings could not be written to {SETTINGS_PATH} ({e}); "
                  "running on the settings in memory.", flush=True)


def _load_locked() -> dict:
    try:
        mtime = os.path.getmtime(SETTINGS_PATH)
    except OSError:
        if _cache["data"] is None or _cache["mtime"] is not None:   # no file (yet, or any more)
            _keep(copy.deepcopy(_cache["data"] or DEFAULTS), None)
        return _cache["data"]
    if mtime == _cache["mtime"] and _cache["data"] is not None:
        return _cache["data"]
    bad = False
    try:
        with open(SETTINGS_PATH) as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            raise ValueError("settings must be a JSON object")
    except (OSError, ValueError):       # unreadable, cut short, or not an object
        if _cache["data"] is None:
            # First read after a start: the defaults are about to replace it
            # (no ESP32 address, JBOD off). Keep what was there for the owner.
            try:
                os.replace(SETTINGS_PATH, SETTINGS_PATH + ".bad")
                print(f"[fan-bridge] {SETTINGS_PATH} could not be read; kept as "
                      f"{os.path.basename(SETTINGS_PATH)}.bad and starting from the defaults.", flush=True)
            except OSError:
                pass
        raw, bad = _cache["data"] or {}, True
    data = _fix_order(_normalize(raw))
    if bad or data != raw:              # bad: put the settings in use back over it
        _keep(data, mtime)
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
            if k in CURVE_KEYS:
                current[k] = clean_curve(v)
            elif k in SPECIAL_KEYS:
                current[k] = _special(k, v)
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
    """Save the current targets and timing as a named preset (overwrites a user preset of that name)."""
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
