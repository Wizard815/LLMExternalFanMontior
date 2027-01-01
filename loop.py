"""
Background control loop (daemon thread started by app.py), a fan writer
thread, and a slower thread that reads actual fan speeds back from the board.

Control model -- one curve, one floor:

  control temp = hottest of (junction, HBM + mem_offset_c) across GPUs
  predicted    = control temp + rise rate * predict_sec   (only when rising)
  target       = max(curve(predicted), load_floor if any GPU is loaded)
                 rounded UP to quantize_pct

  baseline     = what the board runs the fans at on its own (learned from the
                 readback while the board is in charge, or set by hand). A floor at
                 or below it changes nothing, so:

  TAKEOVER  target above baseline and above the floor -> raise at once
  HOLD      target dropped -> keep the floor for hold_sec; the timer does
            not run while the temperature is still rising
  RAMP      step down step_down_pct every step_down_sec
  HANDOFF   the next step would land at/below the baseline -> jump straight
            to min_fan_pct, the board is in charge again

Busy/idle come from the GPU's own power and busy %, and, when argos_url is
set, from Argos (models.py): a request in flight or a model loading is busy
(load floor on, steps 3x slower); nothing loaded is idle (no hold, steps every
idle_step_down_sec). The look-ahead lifts the curve by at most max_step_pct,
and fan_cap_pct (FanCap) caps the floor until it gets hot.

Latency: sensors are read from sysfs (~1 ms) every poll_sec. Fan writes
(sysfs pwm files, ~1 ms) run on their own thread, so a slow write never
delays the next sensor read; only the newest requested value is ever sent.
"""

import collections
import os
import queue
import threading
import time

import assist
import config
import evidence
import guard as thermal_guard
import atx_fan
import heat
import power
import mclk
import models
import perf
import sensors

_lock = threading.Lock()
_MAX_LOG_LINES = 200
HISTORY_LEN = 900          # one point per second -> 15 min
PUSH_RETRY_SEC = 5         # back off after a failed fan write
TREND_WINDOW_SEC = 4       # rise rate is a least-squares slope over this window
RISING_C_PER_S = 0.15      # above this the hold timer is paused
BUSY_SLOWDOWN = 3          # step-down interval multiplier while busy
BASELINE_SETTLE_SEC = 20   # wait this long after a handoff before learning the baseline
STUCK_SEC = 30             # the fan loop silent this long = stuck: every fan to 100 %

state = {
    "last_poll_ts": None,      # healthcheck reads this
    "gpus": [],
    "control_c": None,
    "control_card": None,
    "control_source": None,    # "junction" or "HBM 70 + 11"
    "rate_c_per_s": 0.0,
    "predicted_c": None,
    "target_pct": None,
    "floor_pct": None,         # what the fans were last set to (None = unknown)
    "pending_pct": None,       # requested, write in flight
    "baseline_pct": None,      # what the board runs on its own
    "baseline_source": None,   # "learned" | "set"
    "phase": "starting",       # starting|board|boost|hold|ramp|failsafe|paused
    "countdown_sec": 0,        # hold: until first step down; ramp: until next step
    "reason": "",
    "loaded_cards": [],
    "busy": False,             # the GPU (or Argos) says work is on
    "idle": False,             # Argos says nothing is loaded and nothing in flight
    "busy_why": "",
    "dry_run": False,          # no writable fan chip: decisions are shown but not sent
    "latency": None,           # {"detect_to_applied_ms", "write_ms", "pct", "ts"} of the last raise
    "assist_pct": None,        # system (shared) fans' floor when assist is on
    "assist_phase": "off",     # off | ready | assist | curve | hold | ramp
    "assist_why": "",
    "gpu_fan_pct": None,       # what the GPU (owned) fans run at
    "heat": {},
    "perf_mode": None,
    "perf_idle_remaining_sec": 0,
    "board": {"fans": [], "floor_pct": None, "ambient_c": None, "ts": None, "error": None},
    "last_error": None,
    "recent_log": [],
}
history = collections.deque(maxlen=HISTORY_LEN)   # [ts, control_c, floor_pct, driven_fan_avg]
_fan_wake = threading.Event()
_forced = threading.Event()   # the stuck-loop guard wrote the fans itself: write them again


def _log(msg: str) -> None:
    sensors.log(msg)
    line = time.strftime("%H:%M:%S ") + msg
    with _lock:
        state["recent_log"].append(line)
        del state["recent_log"][:-_MAX_LOG_LINES]


def _set(**kw) -> None:
    with _lock:
        state.update(kw)


def get_state_snapshot() -> dict:
    with _lock:
        snap = dict(state)
        snap["recent_log"] = list(state["recent_log"])
        snap["board"] = dict(state["board"])
    snap["mclk"] = mclk.snapshot()
    snap["argos"] = models.snapshot()
    return snap


def get_history(since: float = 0) -> list:
    with _lock:
        return [h for h in history if h[0] > since]


# ---------------------------------------------------------------------------
# Pure decision logic (no I/O, unit-tested in tests/test_controller.py)
# ---------------------------------------------------------------------------

def control_temp(gpus: list, mem_offset):
    """(temp, card, source) the curve runs on: the hottest of junction (or
    edge) and HBM + mem_offset across all GPUs. (None, None, None) if nothing
    is readable."""
    best = (None, None, None)
    for g in gpus:
        cands = [(g.get("fan_curve_c"), g.get("fan_curve_kind") or "junction")]
        if g.get("memory_c") is not None and mem_offset is not None:
            cands.append((g["memory_c"] + mem_offset, f"HBM {g['memory_c']:.0f} + {mem_offset:g}"))
        for v, src in cands:
            if v is not None and (best[0] is None or v > best[0]):
                best = (v, g.get("card"), src)
    return best


def loaded_cards(gpus: list, s: dict) -> list:
    return [g["card"] for g in gpus
            if (g.get("power_w") is not None and g["power_w"] >= s["load_power_w"])
            or (g.get("busy_pct") is not None and g["busy_pct"] >= s["load_busy_pct"])]


def activity(loaded: list, argos: dict) -> tuple:
    """(busy, idle, why). Argos facts are {} when it is off, stale or unreachable."""
    why = []
    if loaded:
        why.append("load on " + ", ".join(loaded))
    if argos.get("inflight"):
        why.append(f"{argos['inflight']} request{'s' if argos['inflight'] != 1 else ''} in flight"
                   + (f" ({', '.join(argos['apps'])})" if argos.get("apps") else ""))
    if argos.get("loading"):
        why.append("loading " + ", ".join(argos["loading"]))
    if argos.get("queued"):
        why.append(f"{argos['queued']} waiting for a model")
    busy = bool(why)
    idle = bool(argos) and argos.get("idle") and not loaded
    if idle:
        why.append("no model loaded")
    return busy, bool(idle), "; ".join(why)


class LostCards:
    """A card that was readable and now is not: it may be hung and still hot,
    and the other card's temperature says nothing about it."""

    def __init__(self):
        self.seen = {}            # pci (or card name) -> [card name, polls missed]

    def update(self, gpus: list, s: dict) -> list:
        """-> names of the cards missed for failsafe_after_polls polls or more."""
        here = {g.get("pci") or g.get("card"): g.get("card") for g in gpus}
        for key, name in here.items():
            self.seen[key] = [name, 0]
        for key, v in self.seen.items():
            if key not in here:
                v[1] += 1
        return [name for name, missed in self.seen.values() if missed >= s["failsafe_after_polls"]]


KFD_PROC = "/sys/class/kfd/kfd/proc"


def gpu_procs(root: str = KFD_PROC) -> set:
    """PIDs of the programs holding memory on an AMD GPU (the kernel's KFD
    list). Empty when nothing does, or the list can't be read."""
    out = set()
    try:
        pids = os.listdir(root)
    except OSError:
        return out
    for pid in pids:
        try:
            for name in os.listdir(os.path.join(root, pid)):
                if name.startswith("vram_"):
                    with open(os.path.join(root, pid, name)) as f:
                        if int(f.read().strip() or 0) > 0:
                            out.add(pid)
                            break
        except (OSError, ValueError):
            continue          # it exited while we looked
    return out


class ProcWatch:
    """A program that just appeared on a GPU is about to work: count that as
    busy for gpu_proc_boost_sec, before any power or temperature shows it."""

    def __init__(self):
        self.seen = None
        self.until = 0.0

    def update(self, pids: set, now: float, s: dict) -> bool:
        if self.seen is not None and pids - self.seen:
            self.until = now + s["gpu_proc_boost_sec"]
        self.seen = set(pids)
        return now < self.until


class StuckGuard:
    """Nothing else moves the fans if the loop hangs (a sensor read on a hung
    card), and the GPU blower has no other controller. After STUCK_SEC without
    a poll, set every fan we drive to 100 %; the loop takes them back when it
    runs again."""

    def __init__(self, fans, started: float):
        self.fans = fans
        self.started = started
        self.stuck = False

    def check(self, last_poll_ts, now: float) -> None:
        if now - (last_poll_ts or self.started) < STUCK_SEC:
            self.stuck = False
            return
        if self.stuck:
            return
        _log(f"The fan loop has been silent for {STUCK_SEC}s: all fans to 100%.")
        self.stuck = self.fans.set_floors(100, 100)     # False: try again next time
        _forced.set()

    def run(self) -> None:
        while True:
            time.sleep(2)
            self.check(state["last_poll_ts"], time.time())


class FanCap:
    """Holds the floor at fan_cap_pct until the control temperature reaches
    fan_cap_release_c (or failsafe / lost sensors). Once lifted it stays lifted
    until the temperature has been under the release point for hold_sec: MI50
    junction swings 5-10 C every half second under load, and a cap that
    flipped with every reading kept the fans from ever spinning up."""

    def __init__(self):
        self.hot_ts = None   # last time the cap was lifted by heat

    def apply(self, desired, phase: str, temp, s: dict, now: float):
        cap = s.get("fan_cap_pct") or 100
        if desired is None or cap >= 100:
            return desired
        if phase in ("emergency", "failsafe") or temp is None or temp >= s.get("fan_cap_release_c", 98):
            self.hot_ts = now
            return desired
        if self.hot_ts is not None and now - self.hot_ts < s.get("hold_sec", 30):
            return desired
        self.hot_ts = None
        return min(desired, cap)


def compute_target(temp_c, loaded: list, s: dict, rate: float = 0.0, now_c=None, why: str = ""):
    """(target %, reason). temp_c is the (predicted) control temperature,
    now_c the measured one: the look-ahead lifts the curve by at most
    max_step_pct above what the measured temperature asks for. loaded: cards
    (or reasons) that turn the load floor on; why: the busy reason to show."""
    curve = sensors.curve_pct_for_temp(temp_c, s["thresholds"]) if temp_c is not None else 0
    if now_c is not None and temp_c is not None and temp_c > now_c:
        curve = min(curve, sensors.curve_pct_for_temp(now_c, s["thresholds"]) + s.get("max_step_pct", 100))
    load = s["load_floor_pct"] if loaded else 0
    raw = max(curve, load)
    q = max(1, s["quantize_pct"])
    target = min(100, -(-raw // q) * q) if raw > 0 else 0   # round up
    target = max(target, s["min_fan_pct"])
    if raw == 0:
        reason = "below curve"
    elif load >= curve:
        reason = why or f"load on {', '.join(loaded)}"
    else:
        reason = f"curve at {temp_c:.0f}\u00b0C" + (f", rising {rate:.1f}\u00b0C/s" if rate >= RISING_C_PER_S else "")
    return target, reason


class Trend:
    """Least-squares slope of the control temperature over the last few seconds."""

    def __init__(self, window: float = TREND_WINDOW_SEC):
        self.window = window
        self.pts = collections.deque()

    def add(self, ts: float, temp: float) -> float:
        self.pts.append((ts, temp))
        while self.pts and ts - self.pts[0][0] > self.window:
            self.pts.popleft()
        if len(self.pts) < 3 or self.pts[-1][0] - self.pts[0][0] < 0.8:
            return 0.0
        n = len(self.pts)
        mt = sum(p[0] for p in self.pts) / n
        mv = sum(p[1] for p in self.pts) / n
        den = sum((p[0] - mt) ** 2 for p in self.pts)
        return sum((p[0] - mt) * (p[1] - mv) for p in self.pts) / den if den else 0.0


def predict(temp: float, rate: float, s: dict) -> float:
    """Look ahead along a rising trend (never below the measured temp, capped at +15 C)."""
    if rate <= 0 or not s["predict_sec"]:
        return temp
    return temp + min(15.0, rate * s["predict_sec"])


class FloorController:
    """Decides the fan minimum. `floor` is what the fans were actually set to
    (only changed through commit()). Pure: no I/O, no threads."""

    def __init__(self):
        self.floor = None
        self.needed_ts = None      # last poll while holding (None = not holding)
        self.held = 0.0            # seconds held so far (not counted while rising)
        self.last_step_ts = None
        self.rise_ts = None        # when the current raise was first detected (for latency)

    def commit(self, pct: int) -> None:
        self.floor = pct
        if self.rise_ts is not None and pct is not None:
            self.rise_ts = None

    def adopt(self, pct: int, now: float) -> None:
        """Take over a floor found on the fans at start-up: hold it, then ramp."""
        self.floor = pct
        self.needed_ts = now
        self.held = 0.0
        self.last_step_ts = None

    def decide(self, target: int, now: float, s: dict, rising: bool = False, baseline=None,
               busy: bool = False, idle: bool = False):
        """Returns (desired floor, phase, countdown_sec). busy: steps come
        BUSY_SLOWDOWN x slower; idle (Argos: nothing loaded): no hold, steps
        every idle_step_down_sec."""
        lo = s["min_fan_pct"]
        noop = max(lo, baseline or 0)        # a floor at or below this changes nothing

        # Nothing to add on top of what the board already does.
        if target <= noop and (self.floor is None or self.floor <= noop):
            self.needed_ts = self.last_step_ts = self.rise_ts = None
            return lo, "board", 0

        # Takeover / boost: straight up.
        if self.floor is None or target >= self.floor:
            if self.floor is None or target > self.floor:
                self.rise_ts = self.rise_ts or now
            self.needed_ts = now
            self.held = 0.0
            self.last_step_ts = None
            return target, "boost", 0

        # target < floor: hold first. Never start coming down while still heating up:
        # a rising poll pauses the timer (it used to restart it, so 1 C sensor jitter
        # could keep the fans pinned at the floor indefinitely).
        if self.needed_ts is None:
            self.needed_ts = now
            self.held = 0.0
        elif not rising:
            self.held += now - self.needed_ts
        self.needed_ts = now
        held = self.held
        hold = 0 if idle else s["hold_sec"]
        if held < hold:
            return self.floor, "hold", round(hold - held)

        # Ramp down; hand straight back to the board once the next step stops mattering.
        every = s.get("idle_step_down_sec", 5) if idle else s["step_down_sec"] * (BUSY_SLOWDOWN if busy else 1)
        if self.last_step_ts is None or now - self.last_step_ts >= every:
            self.last_step_ts = now
            nxt = max(target, self.floor - s["step_down_pct"])
            if nxt <= noop:
                return lo, "ramp", 0
            return nxt, "ramp", round(every) if nxt > target else 0
        return self.floor, "ramp", round(every - (now - self.last_step_ts))


class FanWriter:
    """Sends fan-minimum writes on its own thread. Only the newest request
    is sent; results come back through `results` for the loop to commit."""

    def __init__(self, fans):
        self.fans = fans
        self.results = queue.Queue()
        self._want = None
        self._cv = threading.Condition()

    def request(self, pct: int, detect_ts, system_pct=None, gpu_pct=None) -> None:
        """pct: the controller's floor; system_pct: system fan floor (None = same
        as pct); gpu_pct: what the GPU fans get (None = same as pct)."""
        with self._cv:
            self._want = (pct, pct if system_pct is None else system_pct,
                          pct if gpu_pct is None else gpu_pct, detect_ts)
            self._cv.notify()

    def run(self) -> None:
        while True:
            with self._cv:
                while self._want is None:
                    self._cv.wait()
                pct, sys_pct, gpu_pct, detect_ts = self._want
                self._want = None
            t0 = time.time()
            ok = True if self.fans is None else self.fans.set_floors(gpu_pct, sys_pct)
            t1 = time.time()
            self.results.put({"pct": pct, "sys": sys_pct, "gpu": gpu_pct, "ok": ok, "detect_ts": detect_ts, "t0": t0, "t1": t1})
            if ok:
                _fan_wake.set()
            else:
                time.sleep(PUSH_RETRY_SEC)


# ---------------------------------------------------------------------------
# Threads
# ---------------------------------------------------------------------------

def _make_fans():
    try:
        return atx_fan.AtxFanController()
    except (FileNotFoundError, PermissionError, KeyError, ValueError) as e:
        _log(f"No fan control ({e}). Running in dry-run: decisions are shown, nothing is sent.")
        return None


def run_forever(fans) -> None:
    ctl = FloorController()
    fan_cap = FanCap()
    trend = Trend()
    perf_ctl = perf.PerfController()
    tguard = thermal_guard.Guard(background=True)
    heat_ctl = heat.HeatEase()
    heat_state = {}
    asst = assist.Assist()
    sys_applied = None          # system fan floor last written (assist on)
    gpu_applied = None          # GPU fan floor last written
    procs_watch = ProcWatch()
    lost_cards, was_lost = LostCards(), []
    owned_min = fans.owned_min_pct if fans is not None else 0
    has_owned = fans is None or bool(fans.owned)
    writer = FanWriter(fans)
    threading.Thread(target=_supervise, args=(writer.run,), daemon=True, name="fan-writer").start()
    no_temps = 0
    last_phase = None
    pending = None              # (floor, system pct, gpu pct) requested from the writer, not yet answered
    last_change_ts = time.time()
    learned_baseline = None
    last_hist_ts = 0.0
    _set(dry_run=fans is None)

    # Adopt whatever floor the fans already have (e.g. left by a restart), then hold/ramp it down normally.
    if fans is not None:
        try:
            st0 = fans.read_status()
            tiers0 = config.load()["assist_enabled"] and fans.owned
            found = st0.get("owned_pct") if tiers0 else st0.get("floor_pct")
            if found is not None:
                ctl.adopt(int(found), time.time())
                _log(f"Fans are currently held at {found}%.")
        except Exception as e:
            _log(f"Could not read the current fan setting ({e}); will set it on the first cycle.")

    while True:
        s = config.load()
        now = time.time()
        if _forced.is_set():
            _forced.clear()
            sys_applied = gpu_applied = pending = None

        # Results from the writer thread.
        while True:
            try:
                r = writer.results.get_nowait()
            except queue.Empty:
                break
            if (r["pct"], r["sys"], r["gpu"]) == pending:
                pending = None
            if not r["ok"]:
                _log(f"Setting fan minimum to {r['pct']}% failed; retrying in {PUSH_RETRY_SEC}s.")
                continue
            old = ctl.floor
            ctl.commit(r["pct"])
            if r["sys"] != sys_applied and r["pct"] != r["sys"]:
                _log(f"System fans \u2192 {r['sys']}% ({state['assist_why'] or 'handed back'})." if r["sys"]
                     else "System fans handed back to the board.")
            sys_applied, gpu_applied = r["sys"], r["gpu"]
            last_change_ts = r["t1"]
            if r["pct"] == old:
                continue                 # only the system fans changed
            write_ms = round((r["t1"] - r["t0"]) * 1000)
            if old is None or r["pct"] > old:
                lat = {"pct": r["pct"], "write_ms": write_ms, "ts": r["t1"],
                       "detect_to_applied_ms": round((r["t1"] - r["detect_ts"]) * 1000) if r["detect_ts"] else None}
                _set(latency=lat)
                took = f"{lat['detect_to_applied_ms']} ms after detection" if lat["detect_to_applied_ms"] is not None else f"{write_ms} ms"
                _log(f"{'Takeover' if (old or 0) <= (state['baseline_pct'] or s['min_fan_pct']) else 'Raised'}: "
                     f"fan minimum \u2191 {r['pct']}% ({state['reason']}), set {took}.")
            elif r["pct"] <= s["min_fan_pct"]:
                _log(f"Handed back to the board's own fan curve.")
            else:
                _log(f"Fan minimum \u2193 {r['pct']}%.")

        if s["paused"]:
            if last_phase != "paused":
                _log("Paused. The fan minimum is left where it is.")
                perf_ctl.release()
            last_phase = "paused"
            _set(phase="paused", countdown_sec=0, last_poll_ts=now)
            time.sleep(s["poll_sec"])
            continue

        gpus = sensors.get_gpu_sensors()
        lost = lost_cards.update(gpus, s)
        if lost != was_lost:
            _log(f"No readings from {', '.join(lost)}: fans at least {s['failsafe_fan_pct']}%." if lost
                 else "All cards are readable again.")
            was_lost = lost
            trend = Trend()       # the hottest card changed: that jump is not heating
        temp, card, source = control_temp(gpus, s["mem_offset_c"])
        rate, predicted = 0.0, None
        loaded = loaded_cards(gpus, s)
        busy, idle, busy_why = activity(loaded, models.fresh())
        procs = gpu_procs()
        working = busy               # real work: only this turns the (loud) load floor on
        if procs_watch.update(procs, now, s):
            busy, idle = True, False
            busy_why = "; ".join(x for x in (busy_why, "a program just started on a GPU") if x)

        if temp is None:
            no_temps += 1
            err = "No GPU sensors readable (sysfs and rocm-smi returned nothing)."
            if no_temps == 1:
                _log(err)
            if no_temps < s["failsafe_after_polls"]:
                _set(gpus=gpus, last_poll_ts=now, last_error=err)
                time.sleep(s["poll_sec"])
                continue
            target, reason = s["failsafe_fan_pct"], "sensors lost"
        else:
            if no_temps >= s["failsafe_after_polls"]:
                _log("GPU sensors back.")
            no_temps = 0
            try:
                perf_state = perf_ctl.update(gpus, s, now, _log)
            except Exception as e:
                _log(f"Perf control error: {e} -> back to high.")
                try:
                    perf_ctl.release()
                except Exception:
                    pass
                perf_state = {"perf_mode": "error (high)", "perf_idle_remaining_sec": 0}
            _set(**perf_state)
            try:
                tguard.check(gpus, s, now, _log)
            except Exception as e:
                _log(f"Thermal guard error: {e}")
            _set(**tguard.state(s))
            rate = trend.add(now, temp)
            predicted = predict(temp, rate, s)
            floor_on = [busy_why] if working and s["load_floor_pct"] > 0 else []
            target, reason = compute_target(predicted, floor_on, s, rate, now_c=temp, why=busy_why)
            if busy_why and busy_why not in reason:
                reason = f"{reason}; {busy_why}"

        # Baseline: what the board does on its own with the driven fans. Learned while
        # it is in charge and settled. Fans we don't drive (the CPU fan) don't count.
        with _lock:
            board_st = dict(state["board"])
        fan_pcts = [f["pct"] for f in board_st.get("fans", []) if f.get("driven") and f.get("pct") is not None]
        # Any reading clearly above our minimum is the board's own choice, so it counts too.
        if (pending is None and fan_pcts and board_st.get("ts")
                and board_st["ts"] - last_change_ts > BASELINE_SETTLE_SEC
                and ((ctl.floor or 0) <= s["min_fan_pct"] or min(fan_pcts) > (ctl.floor or 0) + 2)):
            learned_baseline = min(fan_pcts)
        tiers = s["assist_enabled"] and has_owned
        if tiers:
            # Tiers: the floor drives only the GPU (owned) fans; the board never runs
            # them, so their own idle duty is the baseline.
            baseline, b_src = owned_min, "GPU fan idle"
        elif s["board_baseline_pct"]:
            baseline, b_src = s["board_baseline_pct"], "set"
        else:
            baseline, b_src = learned_baseline, ("learned" if learned_baseline is not None else None)

        # Rising only matters once the temp is on the curve; below its first point
        # (e.g. idle 49/50 C flicker) it must not stall the step-down.
        curve_start = min((p[0] for p in s["thresholds"]), default=0)
        rising = rate >= RISING_C_PER_S and temp is not None and temp >= curve_start
        desired, phase, countdown = ctl.decide(target, now, s, rising=rising, baseline=baseline,
                                               busy=busy, idle=idle)
        if no_temps >= s["failsafe_after_polls"]:
            phase = "failsafe"
        if lost and temp is not None:
            desired = max(desired or 0, s["failsafe_fan_pct"], ctl.floor or 0)
            ctl.needed_ts, ctl.held, ctl.last_step_ts = now, 0.0, None
            phase, countdown, reason = "failsafe", 0, f"no readings from {', '.join(lost)}"

        capped = fan_cap.apply(desired, phase, temp, s, now)
        if capped != desired:
            desired = capped
            reason = f"{reason}; capped at {capped}%"

        gpu_fan = max(desired if desired is not None else 0, owned_min) if has_owned else desired
        gpu_write = desired
        if procs and has_owned:      # something holds a GPU: keep the GPU fan a step up
            gpu_write = max(desired, s["gpu_proc_floor_pct"])
            gpu_fan = max(gpu_fan, s["gpu_proc_floor_pct"])
        if tiers:
            sys_want, a_phase, a_why = asst.decide(temp, gpu_fan, now, s, failsafe=phase == "failsafe")
        else:
            asst.decide(None, None, now, {**s, "assist_enabled": False})
            sys_want, a_phase, a_why = desired, "off", ""
        want = (desired, sys_want, gpu_write)
        if want != (ctl.floor, sys_applied, gpu_applied) and want != pending:
            pending = want
            writer.request(desired, ctl.rise_ts if ctl.floor is None or desired > ctl.floor else None,
                           sys_want, gpu_write)

        if temp is not None:
            try:
                # "The fans can't keep up": every fan we drive is already at 100 %.
                maxed = assist.fans_maxed(gpu_fan, sys_want if tiers else None, {**s, "assist_enabled": tiers})
                heat_state = heat_ctl.update(gpus, s, now, maxed, busy, _log)
            except Exception as e:
                _log(f"Heat ease error: {e}")

        if s.get("evidence_enabled"):
            try:
                if now - evidence._last_sample >= s["evidence_sec"]:
                    with _lock:
                        board_fans = [{"name": f.get("name"), "pct": f.get("pct"), "rpm": f.get("rpm")}
                                      for f in state["board"].get("fans", [])]
                    evidence.sample(now, gpus, power.cards(), heat_state.get("heat"), {
                        "control_c": round(temp, 1) if temp is not None else None,
                        "floor": ctl.floor, "pending": pending, "want": desired, "phase": phase,
                        "gpu_fan": gpu_fan, "assist": sys_want if tiers else None, "assist_phase": a_phase,
                        "cap_lifted": fan_cap.hot_ts is not None, "board": board_fans,
                        "reason": reason}, models.fresh(), s["evidence_sec"])
            except Exception as e:
                _log(f"Evidence sample error: {e}")

        if phase != last_phase and phase == "hold" and last_phase not in (None, "starting"):
            _log(f"Need dropped to {target}%: holding {ctl.floor}% for {s['hold_sec']:.0f}s"
                 " (paused while temps are still rising), then stepping down.")
        last_phase = phase

        with _lock:
            if now - last_hist_ts >= 1:
                last_hist_ts = now
                history.append([round(now, 1),
                                round(temp, 1) if temp is not None else None,
                                ctl.floor,
                                round(sum(fan_pcts) / len(fan_pcts)) if fan_pcts else None])
            state.update(
                gpus=gpus, control_c=temp, control_card=card, control_source=source,
                rate_c_per_s=round(rate, 2), predicted_c=round(predicted, 1) if predicted is not None else None,
                target_pct=target, floor_pct=ctl.floor, pending_pct=pending,
                baseline_pct=baseline, baseline_source=b_src,
                phase=phase, countdown_sec=countdown, reason=reason,
                loaded_cards=loaded, busy=busy, idle=idle, busy_why=busy_why, last_poll_ts=now,
                gpu_fan_pct=gpu_fan, assist_pct=sys_want if tiers else None, assist_phase=a_phase,
                assist_why=a_why, heat=heat_state.get("heat", {}),
                last_error=(f"No readings from {', '.join(lost)}." if lost
                            else None if temp is not None else state["last_error"]),
            )
        time.sleep(s["poll_sec"])


def _fan_poller(fans) -> None:
    """Reads actual fan speeds from the board. Woken early right after a change."""
    while True:
        try:
            st = fans.read_status()
            with _lock:
                state["board"] = {**st, "ts": time.time(), "error": None}
        except Exception as e:
            with _lock:
                state["board"] = {**state["board"], "error": str(e)[:200]}
        _fan_wake.wait(config.load()["fan_poll_sec"])
        if _fan_wake.is_set():
            _fan_wake.clear()
            time.sleep(1.5)  # read once soon after a change (fans are still spooling), then normal pace


def _supervise(target, *args) -> None:
    # A crash must never leave the fans unmanaged: log it and restart.
    name = getattr(target, "__qualname__", repr(target))
    while True:
        try:
            target(*args)
        except Exception as e:
            _log(f"{name} crashed: {e!r}; restarting in 2 s.")
            _set(last_error=f"{name} crashed: {e!r}")
            time.sleep(2)


def start_background_thread() -> threading.Thread:
    fans = _make_fans()
    if fans is not None:
        # On a normal stop (SIGTERM from docker), give the fans back to the board.
        import atexit
        atexit.register(fans.release)
        threading.Thread(target=_supervise, args=(StuckGuard(fans, time.time()).run,),
                         daemon=True, name="stuck-guard").start()
    t = threading.Thread(target=_supervise, args=(run_forever, fans), daemon=True, name="fan-loop")
    t.start()
    if fans is not None:
        threading.Thread(target=_supervise, args=(_fan_poller, fans), daemon=True, name="fan-poller").start()
    threading.Thread(target=_supervise, args=(models.run_forever, _log), daemon=True, name="argos").start()
    mclk.start_thread(_log)
    return t
