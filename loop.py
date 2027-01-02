"""
Background control loop (daemon thread started by app.py), an iLO writer
thread, and a slower thread that reads actual fan speeds back from iLO.

Control model -- hold the GPUs at a target temperature with the least fan:

  over      = the GPU sensor closest to (or past) its target:
              max over GPUs of (junction - target_c, HBM - hbm_target_c),
              each target capped at the card's own crit - CRIT_MARGIN_C
  predicted = over + rise rate * predict_sec      (only while rising)

  baseline  = what iLO runs the fans at on its own (learned from the
              readback while iLO is in charge, or set by hand). A minimum at
              or below it changes nothing.

  ILO        under target and not in control: iLO runs the fans alone
  RAISE      predicted over target: add raise_pct_per_c per degree over
             (min quantize_pct, max 25 %) every raise_every_sec. The first
             raise starts from what the fans are actually doing, so a
             takeover never lands below iLO's own speed and does nothing.
  EMERGENCY  over by emergency_over_c or more: 100 % at once
  STEADY     within deadband_c under target, or still heating: keep the
             minimum. A long load settles here: the lowest speed that
             holds the target, no hunting.
  HOLD       more than deadband_c under target: wait until hold_sec after
             the last time it was over target
  RAMP       step down step_down_pct every step_down_sec (3x slower while
             busy; every idle_step_down_sec when nothing is loaded, or with
             no work and 2 x deadband_c under target). Under bursty work a
             speed that proved too low is remembered for remember_sec, so a
             chat settles on one speed instead of sawing. Once the next step
             would be at or below the baseline, hand straight back to iLO.

Busy/idle come from the GPUs' own power and busy %, and, when argos_url is
set, from Argos (models.py): a request in flight or a model loading is busy;
nothing loaded is idle. busy_floor_pct (0 = off) is a minimum while busy.

Latency: sensors are read from sysfs (~1 ms) every poll_sec. iLO PATCHes
(0.3-2 s) run on their own thread, so a slow iLO never delays the next
sensor read; only the newest requested value is ever sent.
"""

import atexit
import collections
import os
import queue
import threading
import time

import assist
import config
import gpufans
import guard as thermal_guard
import evidence
import heat
import power
import ilo_fan
import jbod
import mclk
import models
import nvcool
import perf

_lock = threading.Lock()
_MAX_LOG_LINES = 200
HISTORY_LEN = 900          # one point per second -> 15 min
PUSH_RETRY_SEC = 5         # back off after a failed PATCH
FAIL_LOG_EVERY_SEC = 60    # a failure that repeats is logged this often
STUCK_SEC = 20             # no finished pass of the control loop for this long: it is stuck
TREND_WINDOW_SEC = 4       # rise rate is a least-squares slope over this window
RISING_C_PER_S = 0.15      # above this the fans never step down
FALLING_C_PER_S = 0.1      # falling this fast after a raise: give it time before adding more
BUSY_SLOWDOWN = 3          # step-down interval multiplier while busy
MAX_RAISE_PCT = 25         # biggest single raise (emergency aside)
BASELINE_SETTLE_SEC = 20   # wait this long after a handoff before learning the baseline

state = {
    "last_poll_ts": None,      # healthcheck reads this
    "gpus": [],
    "control_c": None,         # temperature of the sensor closest to its target
    "control_card": None,
    "control_source": None,    # "junction" | "HBM" | "edge(fallback)"
    "control_target_c": None,  # that sensor's target (after the crit cap)
    "over_c": None,            # control_c - control_target_c (negative = room left)
    "rate_c_per_s": 0.0,
    "predicted_c": None,
    "target_pct": None,        # the minimum this cycle asks for
    "floor_pct": None,         # what iLO has accepted (None = unknown)
    "pending_pct": None,       # requested, PATCH in flight
    "baseline_pct": None,      # what iLO runs on its own
    "baseline_source": None,   # "learned" | "set"
    "phase": "starting",       # starting|ilo|raise|steady|hold|ramp|emergency|failsafe|paused
    "countdown_sec": 0,        # hold: until first step down; ramp: until next step
    "reason": "",
    "loaded_cards": [],
    "busy": False,             # GPUs (or Argos) say work is on
    "idle": False,             # Argos says nothing is loaded and nothing in flight
    "busy_why": "",
    "dry_run": False,          # no iLO creds: decisions are shown but not sent
    "latency": None,           # {"detect_to_applied_ms", "patch_ms", "pct", "ts"} of the last raise
    "tiers": False,            # GPU fans on the curve, iLO as the assist (assist.py)
    "assist_pct": None,        # iLO fan minimum from the assist (tiers on)
    "assist_phase": "off",     # off | ready | assist | curve | hold | ramp
    "assist_why": "",
    "gpu_fan_pct": None,       # what the GPU fans (ESP32) were asked for
    "gpu_fans": {},            # gpufans snapshot
    "gpu_fan_cards": [],       # per-card fans: [{pci, card, ch, temp, pct, phase}]
    "perf_mode": None,
    "perf_idle_remaining_sec": 0,
    "ilo": {"fans": [], "floor_pct": None, "ambient_c": None, "ts": None, "error": None},
    "last_error": None,
    "recent_log": [],
}
history = collections.deque(maxlen=HISTORY_LEN)   # [ts, control_c, floor_pct, ilo_fan_avg, control_target_c, gpu_fan_pct, nvidia_c]
_ilo_wake = threading.Event()


def _log(msg: str) -> None:
    ilo_fan.log(msg)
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
        snap["ilo"] = dict(state["ilo"])
    snap["mclk"] = mclk.snapshot()
    snap["argos"] = models.snapshot()
    return snap


def get_history(since: float = 0) -> list:
    with _lock:
        return [h for h in history if h[0] > since]


# ---------------------------------------------------------------------------
# Pure decision logic (no I/O, unit-tested in tests/test_controller.py)
# ---------------------------------------------------------------------------

def _cap(target: float, crit) -> float:
    return min(target, crit - config.CRIT_MARGIN_C) if crit else target


def hottest(gpus: list, s: dict) -> dict:
    """The sensor closest to (or furthest past) its target, across all GPUs:
    {"over", "temp", "target", "card", "source"}; {} if nothing is readable."""
    best = {}
    for g in gpus:
        cands = []
        if g.get("fan_curve_c") is not None:
            cands.append((g["fan_curve_c"], _cap(s["target_c"], g.get("junction_crit_c")), g.get("fan_curve_kind") or "junction"))
        if g.get("memory_c") is not None:
            cands.append((g["memory_c"], _cap(s["hbm_target_c"], g.get("memory_crit_c")), "HBM"))
        for temp, target, src in cands:
            if not best or temp - target > best["over"]:
                best = {"over": temp - target, "temp": temp, "target": target, "card": g.get("card"), "source": src}
    return best


class FanCap:
    """Holds the asked-for minimum at fan_cap_pct until the control temperature
    reaches fan_cap_release_c (or an emergency / lost sensors). Once lifted it
    stays lifted until the temperature has been under the release point for
    hold_sec: MI50 junction swings 5-10 C every half second under load, and a
    cap that flipped with every reading kept the fans from ever spinning up."""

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


def curve_temp(gpus: list, mem_offset) -> dict:
    """Curve mode: the hottest of junction (or edge) and HBM + mem_offset."""
    best = {}
    for g in gpus:
        cands = []
        if g.get("fan_curve_c") is not None:
            cands.append((g["fan_curve_c"], g.get("fan_curve_kind") or "junction"))
        if g.get("memory_c") is not None and mem_offset is not None:
            cands.append((g["memory_c"] + mem_offset, f"HBM +{mem_offset:g}"))
        for v, src in cands:
            if not best or v > best["temp"]:
                best = {"temp": v, "card": g.get("card"), "source": src}
    return best


def curve_pct(temp: float, curve: list) -> float:
    """Linear between points, 0 below the first (iLO decides), last % above the top."""
    if temp < curve[0][0]:
        return 0
    for (t0, p0), (t1, p1) in zip(curve, curve[1:]):
        if temp < t1:
            return p0 + (temp - t0) / (t1 - t0) * (p1 - p0)
    return curve[-1][1]


def loaded_cards(gpus: list, s: dict) -> list:
    return [g["card"] for g in gpus
            if (g.get("power_w") is not None and g["power_w"] >= s["load_power_w"])
            or (g.get("busy_pct") is not None and g["busy_pct"] >= s["load_busy_pct"])]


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


class LostCards:
    """A card that was readable and now is not: it may be hung and still hot,
    and the other card's temperature says nothing about it."""

    def __init__(self):
        self.seen = {}            # pci (or card name) -> [card name, polls missed]

    def update(self, gpus: list, s: dict) -> list:
        """-> names of the cards missed for failsafe_after_polls polls or more."""
        # The rocm-smi fallback gives no PCI address. Such a reading is the card
        # already known under that name, not a new one: otherwise one fallback
        # poll left a "card1" entry that sysfs (which keys by PCI) never fed
        # again, and the failsafe stayed on until a restart.
        names = {v[0]: key for key, v in self.seen.items()}
        here = {}
        for g in gpus:
            pci, card = g.get("pci"), g.get("card")
            if pci and card in self.seen and card != pci:
                del self.seen[card]       # known by name only until now
            here[pci or names.get(card) or card] = card
        for key, name in here.items():
            self.seen[key] = [name, 0]
        for key, v in self.seen.items():
            if key not in here:
                v[1] += 1
        return [name for name, missed in self.seen.values() if missed >= s["failsafe_after_polls"]]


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


def _q_up(pct: float, q: int) -> int:
    q = max(1, q)
    return int(min(100, -(-round(pct) // q) * q)) if pct > 0 else 0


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


def predict(over: float, rate: float, s: dict) -> float:
    """Look ahead along a rising trend (never below now, at most +15 C)."""
    if rate <= 0 or not s["predict_sec"]:
        return over
    return over + min(15.0, rate * s["predict_sec"])


class FloorController:
    """Decides the fan minimum. `floor` is what iLO has actually accepted
    (only changed through commit()). Pure: no I/O, no threads."""

    def __init__(self):
        self.floor = None
        self.hot_ts = None         # last time it was over target (the hold timer runs from here)
        self.last_raise_ts = None
        self.last_step_ts = None
        self.rise_ts = None        # when the current raise was first detected (for latency)
        self.need_pct = None       # a speed that proved too low under this load, + one step
        self.busy_ts = None        # last time the GPUs were busy
        self.pred_raised = False   # a look-ahead-only raise was made this episode

    def commit(self, pct: int) -> None:
        self.floor = pct
        self.rise_ts = None

    def adopt(self, pct: int, now: float) -> None:
        """Take over a floor found on iLO at start-up: hold it, then ramp."""
        self.floor = pct
        self.hot_ts = now
        self.last_step_ts = None

    def _in_control(self, noop: int) -> bool:
        return self.floor is not None and self.floor > noop

    def decide(self, over: float, now: float, s: dict, *, predicted=None, rate=0.0,
               busy=False, idle=False, baseline=None, fans_now=None):
        """over: control temp minus its target (C), rate: how fast it moves
        (C/s). fans_now: what the chassis fans are actually running at (iLO
        readback), if known. Returns (desired floor, phase, countdown_sec, target_pct).

        Three parts:
          approach  from approach_c under the target, a gentle line from what
                    iLO runs on its own up to approach_pct at the target, so
                    the fans come up with the heat instead of all at once.
          over      past the target, raise by raise_pct_per_c per degree (at
                    most max_step_pct), and only once the fans have actually
                    reached the last speed asked for and raise_every_sec has
                    passed: no stacking raises on top of fans still spinning up.
          under     inside the deadband the speed stays put. Below it (and not
                    heating up), after hold_sec from the last time over target,
                    step down step_down_pct every step_down_sec toward the
                    approach line, then hand back to iLO.
        """
        lo, q = s["min_fan_pct"], s["quantize_pct"]
        noop = max(lo, baseline or 0)                  # a floor at or below this changes nothing
        pred = over if predicted is None else max(over, predicted)
        cur = self.floor if self._in_control(noop) else None
        busy_min = _q_up(s["busy_floor_pct"], q) if busy else 0
        rising = rate >= RISING_C_PER_S and over > -2 * s["deadband_c"]
        max_step = max(q, s["max_step_pct"])
        if busy:
            self.busy_ts = now

        if over >= s["emergency_over_c"]:
            self.hot_ts, self.last_raise_ts, self.last_step_ts = now, now, None
            self.rise_ts = self.rise_ts or now
            return 100, "emergency", 0, 100

        # The approach line follows the measured temperature, not the look-ahead:
        # MI50 junction jumps 10-15 C in a second or two when a request starts
        # and the extrapolation turned every such blip into a raise.
        span = s["approach_c"]
        approach = 0
        if span > 0 and s["approach_pct"] > noop and over > -span:
            frac = min(1.0, (over + span) / span)
            approach = noop + frac * (s["approach_pct"] - noop)
        floor_want = max(_q_up(approach, q), busy_min)
        waited = self.last_raise_ts is None or now - self.last_raise_ts >= s["raise_every_sec"]
        start = cur if cur is not None else max(noop, fans_now or 0)

        if over <= 0 < pred:
            # Only the prediction is over target. Allow one small early raise per
            # episode (cleared by a step down or a real overshoot) and don't
            # restart the hold clock: repeated request spikes that never reach
            # the target must not ratchet the fans up.
            if self.pred_raised or (cur is not None and not waited):
                return (cur, "steady", 0, cur) if cur is not None else (lo, "ilo", 0, lo)
            want = max(_q_up(start + q, q), floor_want)
            self.pred_raised = True
            if self.hot_ts is None:
                self.hot_ts = now
            self.last_raise_ts, self.last_step_ts = now, None
            self.rise_ts = self.rise_ts or now
            return want, "raise", 0, want

        if over > 0:
            self.pred_raised = False
        if pred > 0:
            self.hot_ts, self.last_step_ts = now, None
            caught_up = cur is None or fans_now is None or fans_now >= cur - q
            stale = self.last_raise_ts is not None and now - self.last_raise_ts >= 3 * s["raise_every_sec"]
            if cur is not None and (not waited or not (caught_up or stale)):
                return cur, "raise", round(max(0, s["raise_every_sec"] - (now - self.last_raise_ts))), cur
            if cur is not None and rate <= -FALLING_C_PER_S:
                return cur, "steady", 0, cur          # the last raise is already working: wait
            step = min(max_step, max(q, pred * s["raise_pct_per_c"]))
            want = max(_q_up(start + step, q), floor_want)
            want = min(want, _q_up(start + max_step, q)) if cur is not None else want
            self.last_raise_ts = now
            self.rise_ts = self.rise_ts or now
            return want, "raise", 0, want

        if floor_want > noop and floor_want > (cur or 0):
            # On the way up to the target: follow the approach line, max_step at a time.
            if cur is not None and not waited:
                return cur, "approach", round(s["raise_every_sec"] - (now - self.last_raise_ts)), floor_want
            want = min(floor_want, _q_up(start + max_step, q)) if cur is not None else floor_want
            want = max(want, _q_up(noop + 1, q))
            self.hot_ts, self.last_raise_ts, self.last_step_ts = now, now, None
            self.rise_ts = self.rise_ts or now
            return want, "approach", 0, floor_want

        if cur is None:
            self.hot_ts = self.last_step_ts = self.last_raise_ts = self.rise_ts = None
            return lo, "ilo", 0, lo

        # In control and at or under target. Within the deadband, or while
        # heating up, keep the speed: that is where a long load settles.
        if over > -s["deadband_c"] or rising or cur <= floor_want:
            return cur, "steady", 0, cur              # (or already on the approach line)

        # Room to come down: hold_sec after the last time it was over target.
        if self.hot_ts is None:
            self.hot_ts = now
        hold = 0 if idle else s["hold_sec"]
        held = now - self.hot_ts
        if held < hold:
            return cur, "hold", round(hold - held), cur

        # Nothing loaded, or no work and well under target: come down quickly.
        cool = idle or (not busy and over <= -2 * s["deadband_c"])
        every = s["idle_step_down_sec"] if cool else s["step_down_sec"]
        if self.last_step_ts is None or now - self.last_step_ts >= every:
            self.last_step_ts = now
            nxt = max(cur - s["step_down_pct"], floor_want)
            if nxt >= cur:
                return cur, "steady", 0, cur          # on the approach line already
            self.pred_raised = False
            if nxt <= noop:
                self.hot_ts = None
                return lo, "ramp", 0, lo              # iLO takes it from here
            return nxt, "ramp", round(every), nxt
        return cur, "ramp", round(every - (now - self.last_step_ts)), cur

    def decide_curve(self, want: float, now: float, s: dict, *, rising=False,
                     busy=False, idle=False, baseline=None):
        """Curve mode: want is the curve's % for the (predicted) temperature.
        Up at once to the curve; down with the same hold, pace and handoff as
        the target mode. Returns (desired floor, phase, countdown_sec, target_pct)."""
        lo, q = s["min_fan_pct"], s["quantize_pct"]
        noop = max(lo, baseline or 0)
        cur = self.floor if self._in_control(noop) else None
        target = max(_q_up(want, q), _q_up(s["busy_floor_pct"] if busy else 0, q))
        if busy:
            self.busy_ts = now
        if target > noop and (cur is None or target >= cur):
            self.hot_ts, self.last_step_ts = now, None
            if cur is None or target > cur:
                self.rise_ts = self.rise_ts or now
                return target, "raise", 0, target
            return cur, "steady", 0, target
        if cur is None:
            self.hot_ts = self.last_step_ts = self.rise_ts = None
            return lo, "ilo", 0, target
        if rising:
            self.hot_ts = now if self.hot_ts is None else self.hot_ts
            return cur, "steady", 0, target
        if self.hot_ts is None:
            self.hot_ts = now
        hold = 0 if idle else s["hold_sec"]
        if now - self.hot_ts < hold:
            return cur, "hold", round(hold - (now - self.hot_ts)), target
        every = s["idle_step_down_sec"] if idle else s["step_down_sec"] * (BUSY_SLOWDOWN if busy else 1)
        if self.last_step_ts is None or now - self.last_step_ts >= every:
            self.last_step_ts = now
            nxt = max(cur - s["step_down_pct"], target)
            if nxt <= noop:
                return lo, "ramp", 0, target
            return nxt, "ramp", round(every) if nxt > target else 0, target
        return cur, "ramp", round(every - (now - self.last_step_ts)), target


class PerCardFans:
    """A fan per GPU (gpufans.card_map): each mapped card's own curve drives
    its own fan channel, with the same look-ahead limit, hold and step-down as
    the main controller. Unmapped channels get the hottest card's floor. A card
    with no readable sensor, or failsafe, gets the hottest card's floor too."""

    def __init__(self):
        self.ctls, self.trends = {}, {}

    def decide(self, gpus: list, cmap: dict, hottest_pct: int, now: float, s: dict,
               busy=False, idle=False, failsafe=False):
        """-> (pcts per channel, [{"pci", "card", "ch", "temp", "pct", "phase"}])."""
        pcts = [hottest_pct] * gpufans.FAN_COUNT
        per = []
        by = {(g.get("pci") or "").lower(): g for g in gpus}
        for pci, ch in sorted(cmap.items(), key=lambda kv: kv[1]):
            g = by.get(pci)
            ctl = self.ctls.setdefault(pci, FloorController())
            ct = curve_temp([g], s["mem_offset_c"]) if g else {}
            if failsafe or not ct:
                pct, phase = hottest_pct, ("failsafe" if failsafe else "no sensor: hottest card's speed")
            else:
                rate = self.trends.setdefault(pci, Trend()).add(now, ct["temp"])
                ahead = predict(ct["temp"], rate, s)
                want = min(curve_pct(ahead, s["thresholds"]), curve_pct(ct["temp"], s["thresholds"]) + s["max_step_pct"])
                pct, phase, _, _ = ctl.decide_curve(want, now, s, rising=rate >= RISING_C_PER_S and want > 0,
                                                    busy=busy, idle=idle, baseline=s["gpu_fans_min_pct"])
            pcts[ch] = pct
            per.append({"pci": pci, "card": (g or {}).get("card"), "ch": ch + 1,
                        "temp": round(ct["temp"], 1) if ct else None, "pct": max(pct, s["gpu_fans_min_pct"]),
                        "phase": "minimum" if phase == "ilo" else phase})
        return pcts, per

    def unfanned(self, gpus: list, cmap: dict, hottest_pct: int, now: float, s: dict,
                 busy=False, idle=False, failsafe=False):
        """Cards with no fan of its own (not in cmap, or mapped to an empty channel)
        while other cards have one: iLO's chassis fans are all they have, so iLO
        follows the hottest of them on the curve, with hold and step-down.
        -> (pct, {"card", "temp", "phase"}) or (None, None) when every card has a fan."""
        if not cmap:
            return None, None
        rest = [g for g in gpus if (g.get("pci") or "").lower() not in cmap]
        if not rest:
            return None, None
        ctl = self.ctls.setdefault("_unfanned", FloorController())
        ct = curve_temp(rest, s["mem_offset_c"])
        if failsafe or not ct:
            pct, phase = hottest_pct, ("failsafe" if failsafe else "no sensor: hottest card's speed")
        else:
            rate = self.trends.setdefault("_unfanned", Trend()).add(now, ct["temp"])
            ahead = predict(ct["temp"], rate, s)
            want = min(curve_pct(ahead, s["thresholds"]), curve_pct(ct["temp"], s["thresholds"]) + s["max_step_pct"])
            pct, phase, _, _ = ctl.decide_curve(want, now, s, rising=rate >= RISING_C_PER_S and want > 0,
                                                busy=busy, idle=idle)
        ctl.commit(pct)
        return pct, {"card": ct.get("card") if ct else None,
                     "temp": round(ct["temp"], 1) if ct else None, "phase": phase}

    def commit(self, cmap: dict, pcts: list) -> None:
        for pci, ch in cmap.items():
            if pci in self.ctls:
                self.ctls[pci].commit(pcts[ch])


class IloWriter:
    """Sends fan-minimum PATCHes on its own thread. Only the newest request
    is sent; results come back through `results` for the loop to commit."""

    def __init__(self, ilo):
        self.ilo = ilo
        self.results = queue.Queue()
        self._want = None
        self._cv = threading.Condition()

    def request(self, pct: int, detect_ts, main: bool = True) -> None:
        """main: this is the curve's floor (tiers off). False: the assist's."""
        with self._cv:
            self._want = (pct, detect_ts, main)
            self._cv.notify()

    def run(self) -> None:
        while True:
            with self._cv:
                while self._want is None:
                    self._cv.wait()
                pct, detect_ts, main = self._want
                self._want = None
            t0 = time.time()
            ok = True if self.ilo is None else self.ilo.set_fan_floor_pct(pct)
            t1 = time.time()
            self.results.put({"pct": pct, "ok": ok, "detect_ts": detect_ts, "t0": t0, "t1": t1, "main": main})
            if ok:
                _ilo_wake.set()
            else:
                time.sleep(PUSH_RETRY_SEC)


# ---------------------------------------------------------------------------
# Threads
# ---------------------------------------------------------------------------

def _make_ilo():
    try:
        return ilo_fan.IloFanController()
    except (FileNotFoundError, KeyError, ValueError) as e:
        _log(f"No iLO connection ({e}). Running in dry-run: decisions are shown, nothing is sent.")
        return None


_workers = {}


def _helpers(ilo):
    """The iLO writer, the GPU fan sender and the nvidia-smi reader, each on its
    own thread, started once. run_forever is restarted after a crash; making new
    ones each time left the old threads running: a second sender on the same
    serial port, and one more nvidia-smi a second per crash."""
    if not _workers:
        writer, gfans, nv_reader = IloWriter(ilo), gpufans.GpuFans(), nvcool.Reader()
        for name, fn, args in (("ilo-writer", writer.run, ()), ("gpu-fans", gfans.run, ()),
                               ("nvidia-smi", nv_reader.run, (lambda: config.load()["nv_enabled"],))):
            threading.Thread(target=_supervise, args=(fn, *args), daemon=True, name=name).start()
        _workers.update(writer=writer, gfans=gfans, nv_reader=nv_reader)
    writer = _workers["writer"]
    for q in (writer.results, _workers["gfans"].results):     # answers to the run that crashed
        while True:
            try:
                q.get_nowait()
            except queue.Empty:
                break
    return writer, _workers["gfans"], _workers["nv_reader"]


class Watchdog:
    """Raises iLO's fan minimum itself when the control loop stops finishing
    passes. The loop can stand still without crashing (a sensor read that
    hangs in the driver when a card hangs), or crash on every pass. The duct
    fans' ESP32 then fails safe on its own, because its keep-alives stop. iLO
    has no such timeout: it would hold whatever minimum it was last given,
    possibly none, and it cannot see the GPU temperatures."""

    def __init__(self, ilo=None, clock=time.monotonic):
        self.ilo, self.clock = ilo, clock
        self.beat = clock()
        self.tripped = False       # the loop is stuck (said once)
        self.forced = None         # the minimum this put on iLO

    def feed(self) -> None:
        """Called by the loop at the end of every pass."""
        self.beat = self.clock()
        if self.tripped:
            self.tripped = False
            _log("The control loop is running again.")

    def take(self):
        """-> the minimum this put on iLO while the loop stood still, once (else None)."""
        forced, self.forced = self.forced, None
        return forced

    def check(self) -> None:
        s = config.load()
        stuck = self.clock() - self.beat
        if stuck < max(STUCK_SEC, 10 * s["poll_sec"]):
            return
        with _lock:
            known = max(state.get("ilo_want_pct") or 0, state.get("floor_pct") or 0)
        pct = max(s["failsafe_fan_pct"], known)
        if not self.tripped:
            self.tripped = True
            _log(f"The control loop has not finished a pass for {stuck:.0f}s"
                 + (f": setting iLO's fan minimum to {pct}%." if self.ilo is not None else "."))
            _set(phase="failsafe", last_error=f"Control loop stuck for {stuck:.0f}s.")
        if self.ilo is not None and self.forced != pct and self.ilo.set_fan_floor_pct(pct):
            self.forced = pct      # a failed PATCH is tried again on the next check

    def run(self) -> None:
        while True:
            time.sleep(2)
            self.check()


def _on_exit(ilo) -> None:
    """fan-bridge is stopping (docker stop, a rebuild): from here on nobody
    watches the GPU temperatures, so leave iLO at the failsafe minimum or what
    it has, whichever is higher. The next start finds it and steps down as
    usual. Not when paused: then the owner has the fans."""
    try:
        s = config.load()
        if s["paused"]:
            return
        with _lock:
            known = max(state.get("ilo_want_pct") or 0, state.get("floor_pct") or 0)
        pct = max(s["failsafe_fan_pct"], known)
        if ilo.set_fan_floor_pct(pct):
            ilo_fan.log(f"Stopping: iLO's fan minimum left at {pct}%.")
    except Exception as e:
        ilo_fan.log(f"Stopping: could not set iLO's fan minimum ({e}).")


_watchdog = Watchdog()             # fed by the loop; its thread starts in start_background_thread


def run_forever(ilo) -> None:
    ctl = FloorController()
    fan_cap = FanCap()
    trend = Trend()
    perf_ctl = perf.PerfController()
    tguard = thermal_guard.Guard(background=True)
    heat_ctl = heat.HeatEase()
    heat_state = {}
    writer, gfans, nv_reader = _helpers(ilo)
    asst = assist.Assist()
    nv_cool = nvcool.Cooler()
    ilo_fails, ilo_fail_log_ts = 0, 0.0   # PATCHes failed in a row, and when that was last logged
    ilo_applied = None          # what iLO last accepted (curve floor, or the assist's with tiers on)
    gpu_pending = None          # (floor, pcts) asked of the GPU fans, not yet answered
    gpu_pcts = None             # per-channel speeds the GPU fans' ESP32 last accepted
    per_card = PerCardFans()
    procs_watch = ProcWatch()
    lost_cards, was_lost = LostCards(), []
    per_card_state = []
    was_tiers = False
    no_temps = 0
    last_phase = None
    pending = None              # pct requested from the writer, not yet answered
    last_change_ts = time.time()
    learned_baseline = None
    last_hist_ts = 0.0
    _set(dry_run=ilo is None)

    # Adopt whatever floor iLO already has (e.g. left by a restart), then hold/ramp it down normally.
    if ilo is not None:
        try:
            found = ilo.read_status().get("floor_pct")
            if found is not None:
                ctl.adopt(int(found), time.time())
                ilo_applied = int(found)
                _log(f"iLO fan minimum is currently {found}%.")
        except Exception as e:
            _log(f"Could not read the current iLO fan minimum ({e}); will set it on the first cycle.")

    while True:
        s = config.load()
        now = time.time()

        # Results from the writer thread.
        while True:
            try:
                r = writer.results.get_nowait()
            except queue.Empty:
                break
            if r["pct"] == pending:
                pending = None
            if not r["ok"]:
                # Retried every PUSH_RETRY_SEC for as long as iLO is away: say so
                # at once, then once a minute, not 17,000 fsynced lines a day.
                ilo_fails += 1
                if now - ilo_fail_log_ts >= FAIL_LOG_EVERY_SEC:
                    ilo_fail_log_ts = now
                    _log(f"Setting fan minimum to {r['pct']}% failed"
                         + (f" ({ilo_fails} times in a row)" if ilo_fails > 1 else "")
                         + f"; retrying every {PUSH_RETRY_SEC}s.")
                continue
            if ilo_fails:
                _log(f"iLO takes the fan minimum again (after {ilo_fails} failed tries).")
                ilo_fails, ilo_fail_log_ts = 0, 0.0
            prev_ilo, ilo_applied = ilo_applied, r["pct"]
            if r["main"] and r["pct"] == ctl.floor and prev_ilo != ctl.floor:
                _log(f"iLO follows the curve: fan minimum {r['pct']}%.")
                last_change_ts = r["t1"]
                continue
            if not r["main"]:
                last_change_ts = r["t1"]
                _log(f"iLO assist \u2192 {r['pct']}% ({state['assist_why']})." if r["pct"] > s["min_fan_pct"]
                     else f"iLO assist off: iLO runs the chassis fans alone.")
                continue
            old = ctl.floor
            ctl.commit(r["pct"])
            last_change_ts = r["t1"]
            patch_ms = round((r["t1"] - r["t0"]) * 1000)
            if old is None and r["pct"] <= s["min_fan_pct"]:
                _log(f"iLO in control (fan minimum {r['pct']}%).")
            elif old is None or r["pct"] > old:
                lat = {"pct": r["pct"], "patch_ms": patch_ms, "ts": r["t1"],
                       "detect_to_applied_ms": round((r["t1"] - r["detect_ts"]) * 1000) if r["detect_ts"] else None}
                _set(latency=lat)
                took = f"{lat['detect_to_applied_ms']} ms after detection" if lat["detect_to_applied_ms"] is not None else f"{patch_ms} ms"
                _log(f"{'Takeover' if (old or 0) <= (state['baseline_pct'] or s['min_fan_pct']) else 'Raised'}: "
                     f"fan minimum \u2191 {r['pct']}% ({state['reason']}), set on iLO {took}.")
            elif r["pct"] <= s["min_fan_pct"]:
                _log(f"Handed back to iLO (fan minimum {r['pct']}%).")
            else:
                _log(f"Fan minimum \u2193 {r['pct']}%.")

        while True:
            try:
                r = gfans.results.get_nowait()
            except queue.Empty:
                break
            if (r["pct"], r["pcts"]) == gpu_pending:
                gpu_pending = None
            if not r["ok"]:
                _log(f"GPU fans: setting {r['pcts']}% failed ({gfans.error}).")
                continue
            cmap = gpufans.fitted_map(s)
            if cmap and r["pcts"] != gpu_pcts:
                per_card.commit(cmap, r["pcts"])
                _log("GPU fans: " + ", ".join(f"fan {ch + 1} ({pci}) {max(r['pcts'][ch], gpufans.floor_pct(s))}%"
                                              for pci, ch in sorted(cmap.items(), key=lambda kv: kv[1])) + ".")
            gpu_pcts = r["pcts"]
            old = ctl.floor
            if r["pct"] == old or cmap:
                ctl.commit(r["pct"])
                continue
            ctl.commit(r["pct"])
            if old is None or r["pct"] > old:
                lat = {"pct": r["pct"], "patch_ms": round((r["t1"] - r["t0"]) * 1000), "ts": r["t1"],
                       "detect_to_applied_ms": round((r["t1"] - r["detect_ts"]) * 1000) if r["detect_ts"] else None}
                _set(latency=lat)
                _log(f"GPU fans \u2191 {max(r['pct'], gpufans.floor_pct(s))}% ({state['reason']}).")
            else:
                _log(f"GPU fans \u2193 {max(r['pct'], gpufans.floor_pct(s))}%.")

        forced = _watchdog.take()
        if forced is not None:
            # The watchdog raised iLO while this loop stood still: that is what
            # iLO has now. With the chassis fans on the curve, come down from
            # there with the usual hold and steps instead of dropping at once.
            ilo_applied, pending = forced, None
            if not was_tiers:
                ctl.adopt(max(ctl.floor or 0, forced), now)

        if s["paused"]:
            if last_phase != "paused":
                _log("Paused. The fan minimum is left where it is.")
                perf_ctl.release()
            last_phase = "paused"
            # The duct fans keep their speed, but the ESP32 still gets the real
            # temperature, so its backup-fan and full-speed points still work.
            paused_gpus = ilo_fan.get_gpu_sensors()
            gfans.heat(curve_temp(paused_gpus, s["mem_offset_c"]).get("temp"))
            # Pause leaves the fans where they are, which is when the last line
            # of defence matters most: the guard (if switched on) still watches.
            try:
                tguard.check(paused_gpus, s, now, _log)
            except Exception as e:
                _log(f"Thermal guard error: {e}")
            _set(gpus=paused_gpus, phase="paused", countdown_sec=0, last_poll_ts=now, **tguard.state(s))
            _watchdog.feed()
            time.sleep(s["poll_sec"])
            continue

        gpus = ilo_fan.get_gpu_sensors()
        lost = lost_cards.update(gpus, s)
        if lost != was_lost:
            _log(f"No readings from {', '.join(lost)}: fans at least {s['failsafe_fan_pct']}%." if lost
                 else "All cards are readable again.")
            was_lost = lost
            trend = Trend()       # the hottest card changed: that jump is not heating
        curve_mode = True   # the only mode; the targets controller is kept for its step-down helpers
        hot = curve_temp(gpus, s["mem_offset_c"]) if curve_mode else hottest(gpus, s)
        temp = hot.get("temp")
        rate, predicted_over = 0.0, None
        loaded = loaded_cards(gpus, s)
        argos = models.fresh()
        busy, idle, busy_why = activity(loaded, argos)
        procs = gpu_procs()
        if procs_watch.update(procs, now, s):
            busy, idle = True, False
            busy_why = "; ".join(x for x in (busy_why, "a program just started on a GPU") if x)

        # Baseline: what iLO does on its own. Learned while it is in charge and settled.
        with _lock:
            ilo_st = dict(state["ilo"])
        fan_pcts = [f["pct"] for f in ilo_st.get("fans", []) if f.get("pct") is not None]
        fans_avg = round(sum(fan_pcts) / len(fan_pcts)) if fan_pcts else None
        # Any reading clearly above our minimum is iLO's own choice, so it counts too.
        if (pending is None and fan_pcts and ilo_st.get("ts") and not nv_cool.pct
                and ilo_st["ts"] - last_change_ts > BASELINE_SETTLE_SEC
                and ((ctl.floor or 0) <= s["min_fan_pct"] or min(fan_pcts) > (ctl.floor or 0) + 2)):
            learned_baseline = min(fan_pcts)
        tiers = bool(s["assist_enabled"] and gfans.configured(s) and gfans.link_ok())
        if tiers != was_tiers:
            _log("Fan tiers on: the GPU fans follow the curve, iLO's fans assist." if tiers else
                 ("Fan tiers off: iLO follows the curve again"
                  + (f" (GPU fans: {gfans.error or 'ESP32 not answering'}; the ESP32 fails safe on its own)." if s["assist_enabled"] and gfans.configured(s) else ".")))
            was_tiers = tiers
            # The floor belongs to whichever fans follow the curve: the other
            # group must not inherit it. Decided afresh from this cycle on.
            ctl, per_card = FloorController(), PerCardFans()
            gpu_pending = gpu_pcts = None
        if tiers:
            # The curve drives the GPU fans, which nothing else runs: their own minimum is the baseline.
            baseline, b_src = s["gpu_fans_min_pct"], "GPU fan minimum"
        elif s["ilo_baseline_pct"]:
            baseline, b_src = s["ilo_baseline_pct"], "set"
        else:
            baseline, b_src = learned_baseline, ("learned" if learned_baseline is not None else None)

        if temp is None:
            no_temps += 1
            err = "No GPU sensors readable (sysfs and rocm-smi returned nothing)."
            if no_temps == 1:
                _log(err)
            if no_temps < s["failsafe_after_polls"]:
                _set(gpus=gpus, last_poll_ts=now, last_error=err)
                _watchdog.feed()
                time.sleep(s["poll_sec"])
                continue
            # Failsafe: at least failsafe_fan_pct. When the sensors come back the
            # controller holds this and steps down as usual.
            desired = max(s["failsafe_fan_pct"], ctl.floor or 0)
            ctl.hot_ts, ctl.last_step_ts = now, None
            phase, countdown, target, reason = "failsafe", 0, desired, "sensors lost"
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
            try:
                # "Fans uncapped": the cap has released (or there is none), so more fan has been tried.
                uncapped = fan_cap.hot_ts is not None or (s.get("fan_cap_pct") or 100) >= 100
                if tiers:
                    # Tiers: the fans can't keep up once the GPU fans and the iLO assist are both at 100 %.
                    uncapped = assist.fans_maxed(max(ctl.floor or 0, s["gpu_fans_min_pct"]), asst.pct, s)
                heat_state = heat_ctl.update(gpus, s, now, uncapped, busy, _log)
            except Exception as e:
                _log(f"Heat ease error: {e}")
            _set(**heat_state)
            if curve_mode:
                rate = trend.add(now, temp)
                ahead = predict(temp, rate, s)
                # The look-ahead may lift the curve by at most max_step_pct: a
                # request spike (87 C rising 6 C/s) read as 98 C sent the fans to 100%.
                want = min(curve_pct(ahead, s["thresholds"]),
                           curve_pct(temp, s["thresholds"]) + s["max_step_pct"])
                desired, phase, countdown, target = ctl.decide_curve(
                    want, now, s, rising=rate >= RISING_C_PER_S and want > 0,
                    busy=busy, idle=idle, baseline=baseline)
                hot = {**hot, "target": None, "over": None}
                predicted_over = None
                reason = (f"curve at {ahead:.0f}\u00b0C \u2192 {round(want)}%" + (f"; {busy_why}" if busy_why else ""))
            else:
                rate = trend.add(now, hot["over"])
                predicted_over = predict(hot["over"], rate, s)
                desired, phase, countdown, target = ctl.decide(
                    hot["over"], now, s, predicted=predicted_over, rate=rate,
                    busy=busy, idle=idle, baseline=baseline, fans_now=fans_avg)
                reason = _reason(hot, predicted_over, rate, phase, busy_why)

        if lost and temp is not None:
            desired = max(desired or 0, s["failsafe_fan_pct"], ctl.floor or 0)
            ctl.hot_ts, ctl.last_step_ts = now, None
            phase, countdown, target = "failsafe", 0, desired
            reason = f"no readings from {', '.join(lost)}"

        # The fan cap is a noise limit for the chassis fans: it never holds the duct fans back.
        capped = desired if tiers else fan_cap.apply(desired, phase, temp, s, now)
        if capped != desired:
            desired = capped
            reason = f"{reason}; capped at {capped}%"
        detect = ctl.rise_ts if ctl.floor is None or desired > ctl.floor else None
        unf_pct, unf_state = None, None
        duct_temp = None if lost else temp
        gfans.heat(duct_temp)
        if tiers:
            cmap = gpufans.fitted_map(s)
            if cmap:
                pcts, per_card_state = per_card.decide(gpus, cmap, desired, now, s, busy=busy, idle=idle,
                                                       failsafe=phase == "failsafe")
                hot_pci = next((g.get("pci") for g in gpus if g.get("card") == hot.get("card")), None)
                hot_ch = cmap.get((hot_pci or "").lower())
                gpu_fan = max(pcts[hot_ch] if hot_ch is not None else desired, s["gpu_fans_min_pct"])
            else:
                pcts, per_card_state = [desired] * gpufans.FAN_COUNT, []
                gpu_fan = max(desired, s["gpu_fans_min_pct"])
            if procs:          # something holds a GPU: keep the duct fans a step up
                pcts = [max(p, s["gpu_proc_floor_pct"]) for p in pcts]
                gpu_fan = max(gpu_fan, s["gpu_proc_floor_pct"])
            manual = gpufans.manual_pct(s, duct_temp, gpu_fan)
            if manual is not None:
                pcts, gpu_fan = [manual] * gpufans.FAN_COUNT, manual
            want_g = (desired, pcts)
            if want_g != (ctl.floor, gpu_pcts) and want_g != gpu_pending:
                gpu_pending = want_g
                gfans.request(desired, detect, duct_temp, pcts)
            a_pct, a_phase, a_why = asst.decide(temp, gpu_fan, now, s, failsafe=phase == "failsafe")
            ilo_want, ilo_main = max(a_pct, s["min_fan_pct"]), False
            # A card with no fan of its own (only one fan wired so far): iLO follows its curve.
            unf_pct, unf_state = per_card.unfanned(gpus, cmap, desired, now, s, busy=busy, idle=idle,
                                                   failsafe=phase == "failsafe")
            if unf_pct is not None and unf_pct > ilo_want:
                ilo_want = unf_pct
                a_why = (f"{a_why}; " if a_why else "") + (
                    f"{unf_state['card'] or 'a card'} has no GPU fan: iLO follows its curve "
                    f"({unf_state['temp']}\u00b0C \u2192 {unf_pct}%)")
        else:
            gpu_fan = None
            asst.decide(None, None, now, {**s, "assist_enabled": False})
            a_pct, a_phase, a_why = None, ("off" if not s["assist_enabled"] else "no GPU fans"), ""
            ilo_want, ilo_main = desired, True
        if tiers:
            ilo_want = fan_cap.apply(ilo_want, phase, temp, s, now)
        ilo_want = max(ilo_want, s["assist_floor_pct"])
        # NVIDIA cards share the one iLO minimum: the higher of the two wins.
        nv_cards = nv_reader.cards(now) if s["nv_enabled"] else []
        nv_pct = nv_cool.decide(nv_cards, ilo_want, now, s)
        if nv_pct > ilo_want:
            if ilo_main:
                ctl.commit(desired)   # the curve's own answer stands; this only adds to it
            ilo_want, ilo_main, a_why = nv_pct, False, nv_cool.why
        if ilo_want != ilo_applied and ilo_want != pending:
            pending = ilo_want
            writer.request(ilo_want, detect if ilo_main else None, ilo_main)

        if phase != last_phase and last_phase not in (None, "starting"):
            if phase == "hold" and last_phase in ("raise", "approach", "emergency", "failsafe"):
                _log(f"Room again ({reason}): holding {ctl.floor}% for {s['hold_sec']:.0f}s, then stepping down.")
            elif phase == "steady" and last_phase == "raise":
                _log(f"Holding {ctl.floor}%: {reason}.")
            elif phase == "emergency":
                _log(f"Emergency: {reason}. Fans to 100%.")
        last_phase = phase

        if s.get("evidence_enabled"):
            try:
                if now - evidence._last_sample >= s["evidence_sec"]:
                    with _lock:
                        ilo_fans = [{"name": f.get("name"), "pct": f.get("pct")} for f in state["ilo"].get("fans", [])]
                    evidence.sample(now, gpus, power.cards(), heat_state.get("heat"), {
                        "control_c": round(temp, 1) if temp is not None else None,
                        "floor": ctl.floor, "pending": pending, "want": desired, "phase": phase,
                        "cap_lifted": fan_cap.hot_ts is not None, "ilo": ilo_fans,
                        "nv": nv_cards, "nv_pct": nv_pct,
                        "tiers": tiers, "gpu_fan": gpu_fan, "assist": a_pct, "assist_phase": a_phase,
                        "reason": reason}, argos, s["evidence_sec"])
            except Exception as e:
                _log(f"Evidence sample error: {e}")

        with _lock:
            if now - last_hist_ts >= 1:
                last_hist_ts = now
                history.append([round(now, 1),
                                round(temp, 1) if temp is not None else None,
                                ctl.floor, fans_avg,
                                round(hot["target"], 1) if hot.get("target") is not None else None,
                                gpu_fan,
                                max((c["temp_c"] for c in nv_cards), default=None)])
            state.update(
                gpus=gpus, control_c=temp, control_card=hot.get("card"), control_source=hot.get("source"),
                control_target_c=round(hot["target"], 1) if hot.get("target") is not None else None,
                over_c=round(hot["over"], 1) if hot.get("over") is not None else None,
                rate_c_per_s=round(rate, 2),
                predicted_c=(round(hot["target"] + predicted_over, 1) if predicted_over is not None
                             else round(predict(temp, rate, s), 1) if temp is not None and curve_mode else None),
                control_mode=s["control_mode"],
                target_pct=target, floor_pct=ctl.floor, pending_pct=pending,
                baseline_pct=baseline, baseline_source=b_src,
                phase=phase, countdown_sec=countdown, reason=reason,
                loaded_cards=loaded, busy=busy, idle=idle, busy_why=busy_why, last_poll_ts=now,
                tiers=tiers, ilo_want_pct=ilo_want, assist_pct=a_pct, assist_phase=a_phase, assist_why=a_why,
                gpu_fan_pct=gpu_fan, gpu_fans=gfans.snapshot() if gfans.configured(s) else {},
                gpu_fan_cards=per_card_state if tiers else [], gpu_procs=len(procs),
                gpu_fan_unfanned=unf_state,
                nv={"cards": nv_cards, "pct": nv_pct, "why": nv_cool.why if nv_pct else "",
                    "error": nv_reader.error if s["nv_enabled"] else ""},
                last_error=(f"No readings from {', '.join(lost)}." if lost
                            else None if temp is not None else state["last_error"]),
            )
        _watchdog.feed()
        time.sleep(s["poll_sec"])


def _reason(hot: dict, pred: float, rate: float, phase: str, busy_why: str) -> str:
    where = f"{hot['card']} {hot['source']} {hot['temp']:.0f}\u00b0C"
    if hot["over"] > 0:
        why = f"{where}, {hot['over']:.0f}\u00b0C over its {hot['target']:.0f}\u00b0C target"
    elif pred is not None and pred > 0:
        why = f"{where}, rising {rate:.1f}\u00b0C/s toward {hot['target']:.0f}\u00b0C"
    else:
        why = f"{where}, {-hot['over']:.0f}\u00b0C under its {hot['target']:.0f}\u00b0C target"
    return why + (f"; {busy_why}" if busy_why else "")


def _ilo_poller(ilo) -> None:
    """Reads actual fan speeds from iLO. Woken early right after a PATCH."""
    while True:
        try:
            st = ilo.read_status()
            with _lock:
                state["ilo"] = {**st, "ts": time.time(), "error": None}
        except Exception as e:
            with _lock:
                state["ilo"] = {**state["ilo"], "error": str(e)[:200]}
        _ilo_wake.wait(config.load()["ilo_poll_sec"])
        if _ilo_wake.is_set():
            _ilo_wake.clear()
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
    ilo = _make_ilo()
    t = threading.Thread(target=_supervise, args=(run_forever, ilo), daemon=True, name="fan-loop")
    t.start()
    if ilo is not None:
        threading.Thread(target=_supervise, args=(_ilo_poller, ilo), daemon=True, name="ilo-poller").start()
        atexit.register(_on_exit, ilo)
    _watchdog.ilo = ilo
    _watchdog.feed()
    threading.Thread(target=_supervise, args=(_watchdog.run,), daemon=True, name="watchdog").start()
    threading.Thread(target=_supervise, args=(jbod.run_forever, _log), daemon=True, name="jbod").start()
    threading.Thread(target=_supervise, args=(models.run_forever, _log), daemon=True, name="argos").start()
    mclk.start_thread(_log)
    return t
