"""
System fan assist: the GPU fans are the main coolers; the system fans (board
case fans on ATX, the iLO chassis fans on the ML350) only step in when a GPU
fan is already flat out and the card is still getting hot. They are the
counterweight that keeps a card from running on into thermal throttle.

Tiers, in the order they act (assist_enabled on):

  1  GPU fans   follow the fan curve on the hottest card (the normal
                controller: look-ahead, load minimum, hold, step-down)
  2  assist     the system fans stay with the board / iLO until a card is at
                or above assist_start_c AND its GPU fan is at or above
                assist_gpu_fan_pct (it has nothing left to give). Then they
                ramp in a straight line from assist_min_pct at assist_start_c
                to 100 % at assist_full_c. At assist_full_c or above they
                engage whatever the GPU fan reads (counterweight).
                They stay engaged until the card has been under
                assist_release_c for hold_sec, then step down step_down_pct
                every step_down_sec and hand back.
  3  heat ease  (heat.py) unpin clocks, then drop the top HBM state, once
                every driven fan is at 100 % and the card is still too hot
  4  guard      (guard.py) restart the engine containers

assist_mode "curve" instead: the system fans run their own fan curve
(system_thresholds, on the same control temperature) next to the GPU fans'
curve, all the time, with the same hold and step-down. Two fan groups, two
curves; heat ease and the guard still come after.

This file is the same on ATX-AMD and ILO-AMD: pure logic, no I/O.
"""

import math


def ramp_pct(temp: float, s: dict) -> int:
    """Assist % for a control temperature (0 below assist_start_c)."""
    start, full, lo = s["assist_start_c"], s["assist_full_c"], s["assist_min_pct"]
    if temp is None or temp < start:
        return 0
    if temp >= full or full <= start:
        return 100
    return int(round(lo + (temp - start) / (full - start) * (100 - lo)))


def curve_pct(temp, curve: list) -> float:
    """Linear between points, 0 below the first, last % above the top."""
    if temp is None or not curve or temp < curve[0][0]:
        return 0
    for (t0, p0), (t1, p1) in zip(curve, curve[1:]):
        if temp < t1:
            return p0 + (temp - t0) / (t1 - t0) * (p1 - p0) if t1 > t0 else p1
    return curve[-1][1]


def _q_up(pct: float, q: int) -> int:
    q = max(1, int(q or 1))
    return int(min(100, math.ceil(pct / q) * q)) if pct > 0 else 0


class Assist:
    """decide() -> (pct, phase, why). pct 0 = the system fans belong to the
    board / iLO. phase: off | ready | assist | hold | ramp."""

    def __init__(self):
        self.pct = 0
        self.cool_since = None
        self.last_step_ts = None

    def decide(self, temp, gpu_fan_pct, now: float, s: dict, failsafe: bool = False):
        if not s.get("assist_enabled"):
            self.pct, self.cool_since, self.last_step_ts = 0, None, None
            return 0, "off", ""
        q = s.get("quantize_pct", 5)
        if failsafe:
            # Sensors lost: the system fans help at the failsafe speed too.
            self.pct = max(self.pct, _q_up(s.get("failsafe_fan_pct", 60), q))
            self.cool_since, self.last_step_ts = None, None
            return self.pct, "assist", "sensors lost"
        if s.get("assist_mode") == "curve":
            return self._curve(temp, now, s, q)
        gpu_maxed = gpu_fan_pct is not None and gpu_fan_pct >= s["assist_gpu_fan_pct"]
        want = _q_up(ramp_pct(temp, s), q)
        engage = want > 0 and (gpu_maxed or temp >= s["assist_full_c"])
        if engage and want >= self.pct:
            self.pct, self.cool_since, self.last_step_ts = want, None, None
            why = (f"{temp:.0f}°C with the GPU fan at {gpu_fan_pct:.0f}%" if gpu_maxed
                   else f"{temp:.0f}°C, at or past {s['assist_full_c']:.0f}°C")
            return self.pct, "assist", why
        if self.pct == 0:
            return 0, "ready", (f"waits for the GPU fan ({gpu_fan_pct or 0:.0f}% of {s['assist_gpu_fan_pct']}%)"
                                if want > 0 else "")
        # Engaged and the heat is easing.
        if temp is not None and temp >= s["assist_release_c"]:
            self.cool_since, self.last_step_ts = None, None
            return self.pct, "assist", f"{temp:.0f}°C, release under {s['assist_release_c']:.0f}°C"
        self.cool_since = self.cool_since if self.cool_since is not None else now
        held = now - self.cool_since
        if held < s["hold_sec"]:
            return self.pct, "hold", f"cool for {held:.0f} of {s['hold_sec']:.0f}s"
        if self.last_step_ts is None or now - self.last_step_ts >= s["step_down_sec"]:
            self.last_step_ts = now
            nxt = self.pct - s["step_down_pct"]
            self.pct = nxt if nxt >= s["assist_min_pct"] else 0
            return self.pct, "ramp" if self.pct else "ready", "stepping down" if self.pct else "handed back"
        return self.pct, "ramp", "stepping down"


    def _curve(self, temp, now, s, q):
        """Own-curve mode: up at once to the system curve; down after hold_sec
        at step_down_pct every step_down_sec; 0 hands back to the board / iLO."""
        want = _q_up(curve_pct(temp, s["system_thresholds"]), q)
        if want > 0 and want >= self.pct:
            self.pct, self.cool_since, self.last_step_ts = want, None, None
            return want, "curve", f"system curve at {temp:.0f}\u00b0C"
        if self.pct == 0:
            return 0, "ready", ""
        self.cool_since = self.cool_since if self.cool_since is not None else now
        held = now - self.cool_since
        if held < s["hold_sec"]:
            return self.pct, "hold", f"curve wants {want}%, holding {held:.0f} of {s['hold_sec']:.0f}s"
        if self.last_step_ts is None or now - self.last_step_ts >= s["step_down_sec"]:
            self.last_step_ts = now
            self.pct = max(want, self.pct - s["step_down_pct"])
            return self.pct, "ramp" if self.pct else "ready", "stepping down" if self.pct else "handed back"
        return self.pct, "ramp", "stepping down"


def fans_maxed(gpu_fan_pct, assist_pct, s: dict) -> bool:
    """Heat ease's "the fans can't keep up": every fan fan-bridge drives is at
    100 % (the GPU fans, and the system fans too when assist is on)."""
    if gpu_fan_pct is None or gpu_fan_pct < 100:
        return False
    return not s.get("assist_enabled") or (assist_pct or 0) >= 100


# System fan curve for assist_mode "curve" (on the control temperature):
# quiet until the GPU fan has had a go, full by 92 C.
DEFAULT_SYSTEM_CURVE = [[75, 0], [80, 30], [84, 45], [88, 65], [92, 100], [95, 100]]
MODES = ("assist", "curve")

DEFAULTS = {
    "assist_enabled": False,
    "assist_mode": "assist",          # "assist" (counterweight) or "curve" (own curve)
    "system_thresholds": DEFAULT_SYSTEM_CURVE,
    "assist_start_c": 90,
    "assist_full_c": 95,
    "assist_gpu_fan_pct": 95,
    "assist_min_pct": 40,
    "assist_release_c": 86,
    "assist_floor_pct": 0,            # system fans never below, whatever the tiers say
}

SCHEMA = {
    "assist_enabled": (bool, None, None),
    "assist_mode": (str, MODES, None),
    "assist_start_c": (float, 60, 105),
    "assist_full_c": (float, 61, 110),
    "assist_gpu_fan_pct": (int, 50, 100),
    "assist_min_pct": (int, 10, 100),
    "assist_release_c": (float, 50, 104),
    "assist_floor_pct": (int, 0, 100),
}
