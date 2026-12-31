"""
NVIDIA cards with no fan of their own (a Tesla P4): the chassis fans cool them,
through the same iLO minimum as everything else. iLO takes only one minimum, so
the loop uses whichever asks for more: this, or the MI50 side.

Left alone, iLO pulses the fans as such a card starts to heat. So the minimum
rises as soon as the card is working, holds, then steps back down.

Off until nv_enabled. Needs nvidia-smi in the container (runtime: nvidia).
"""
import subprocess
import threading
import time

DEFAULTS = {
    "nv_enabled": False,
    "nv_working_pct": 45,     # chassis minimum while the card works
    "nv_util_pct": 1,         # working: its GPU, encoder or decoder is this busy, or
    "nv_power_w": 18,         # it draws this much and is still heating up
    "nv_start_c": 75,         # hotter than this: ramp from working_pct ...
    "nv_full_c": 88,          # ... to 100 % here
    "nv_up_step_pct": 5,      # per second on the way up
    "nv_hold_sec": 120,       # stay up this long after the work ends
    "nv_step_down_pct": 5,
    "nv_step_down_sec": 15,
}

SCHEMA = {
    "nv_enabled": (bool, None, None),
    "nv_working_pct": (int, 0, 100),
    "nv_power_w": (float, 0, 400),
    "nv_util_pct": (float, 1, 100),
    "nv_start_c": (float, 40, 95),
    "nv_full_c": (float, 41, 100),
    "nv_up_step_pct": (int, 1, 100),
    "nv_hold_sec": (float, 0, 3600),
    "nv_step_down_pct": (int, 1, 100),
    "nv_step_down_sec": (float, 1, 600),
}

READ_EVERY_SEC = 1.0
# Heating up: this many degrees over the coolest reading of the last window.
RISE_C, RISE_SEC = 2.0, 30.0
STALE_SEC = 10.0
_BASE = ["name", "temperature.gpu", "power.draw", "utilization.gpu"]
_EXTRA = ["utilization.encoder", "utilization.decoder"]   # not on every driver


def _num(text: str):
    try:
        return float(text.strip())
    except ValueError:
        return None   # "[N/A]", "[Not Supported]"


def parse(out: str, fields=None) -> list:
    """fields: the names asked for. A card name with a comma in it then still
    reads right: the numbers are counted from the end of the line."""
    n = len(fields) if fields else None
    cards = []
    for line in out.strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < (n or len(_BASE)):
            continue
        if n and len(parts) > n:
            parts = [", ".join(parts[:len(parts) - n + 1])] + parts[len(parts) - n + 1:]
        temp = _num(parts[1])
        if temp is None:
            continue
        busy = [v for v in (_num(p) for p in parts[3:]) if v is not None]
        cards.append({"name": parts[0], "temp_c": temp, "power_w": _num(parts[2]),
                      "busy_pct": max(busy) if busy else None})
    return cards


def read_smi(fields: list) -> str:
    return subprocess.run(["nvidia-smi", f"--query-gpu={','.join(fields)}", "--format=csv,noheader,nounits"],
                          capture_output=True, text=True, timeout=5, check=True).stdout


class Reader:
    """Reads nvidia-smi on its own thread (it takes tens of ms, or hangs)."""

    def __init__(self):
        self._lock = threading.Lock()
        self._cards, self._ts, self.error = [], 0.0, ""
        self._fields = _BASE + _EXTRA

    def poll(self, now: float) -> None:
        try:
            try:
                out = read_smi(self._fields)
            except subprocess.CalledProcessError:
                if self._fields == _BASE:
                    raise
                out = read_smi(_BASE)
                self._fields = _BASE
            cards, err = parse(out, self._fields), ""
        except FileNotFoundError:
            cards, err = [], "nvidia-smi is not in this container (it needs runtime: nvidia)."
        except (subprocess.SubprocessError, OSError) as e:
            cards, err = [], f"nvidia-smi failed: {e}"[:200]
        with self._lock:
            self.error = err or ("" if cards else "nvidia-smi lists no card.")
            if cards:
                self._cards, self._ts = cards, now

    def cards(self, now: float) -> list:
        with self._lock:
            return list(self._cards) if now - self._ts <= STALE_SEC else []

    def run(self, enabled) -> None:
        while True:
            if enabled():
                self.poll(time.time())
            time.sleep(READ_EVERY_SEC)


class Cooler:
    """The chassis minimum the NVIDIA cards ask for (0 = nothing)."""

    def __init__(self):
        self.pct = 0
        self.why = ""
        self._up_ts = self._busy_ts = self._down_ts = None
        self._temps = []          # (time, hottest) of the last RISE_SEC

    def decide(self, cards: list, floor: int, now: float, s: dict) -> int:
        """floor is the minimum without these cards: the ramp starts from it."""
        if not s.get("nv_enabled") or (not cards and self.pct == 0):
            # No reading: iLO still watches the card's sensor itself.
            self.__init__()
            return 0
        want, hot, working = 0, None, False
        if not cards:
            # The readings stopped while the fans were up for a working card
            # (nvidia-smi hung or failed). It may still be hot: hold, then step
            # down as after work, instead of dropping the minimum at once.
            self._temps, rising = [], False
        else:
            hottest = max(c["temp_c"] for c in cards)
            self._temps = [(t, v) for t, v in self._temps if now - t <= RISE_SEC] + [(now, hottest)]
            rising = hottest - min(v for _, v in self._temps) >= RISE_C
        for c in cards:
            temp, power, busy = c["temp_c"], c.get("power_w"), c.get("busy_pct")
            # A model left loaded draws power without working or heating: not enough on its own.
            on = ((busy is not None and busy >= s["nv_util_pct"])
                  or (rising and power is not None and power >= s["nv_power_w"]))
            pct = s["nv_working_pct"] if on else 0
            if temp >= s["nv_start_c"]:
                span = max(s["nv_full_c"] - s["nv_start_c"], 1)
                frac = min((temp - s["nv_start_c"]) / span, 1.0)
                pct = max(pct, round(s["nv_working_pct"] + (100 - s["nv_working_pct"]) * frac))
                on = True
            if pct >= want and on:
                want, hot, working = pct, c, True
        if working:
            self._busy_ts, self._down_ts = now, None
            self.why = f"{hot['name']} working at {hot['temp_c']:.0f}\u00b0C"
            if want > self.pct:
                if self._up_ts is None or now - self._up_ts >= 1:
                    self.pct = min(want, max(self.pct, floor) + s["nv_up_step_pct"])
                    self._up_ts = now
                return self.pct
        if self.pct == 0:
            return 0
        if self._busy_ts is not None and now - self._busy_ts < s["nv_hold_sec"]:
            if not working:
                self.why = (f"{'holding after NVIDIA work' if cards else 'no NVIDIA reading: holding'}, "
                            f"{s['nv_hold_sec'] - (now - self._busy_ts):.0f}s left")
            return self.pct
        if self._down_ts is None or now - self._down_ts >= s["nv_step_down_sec"]:
            self._down_ts = now
            self.pct = max(want, self.pct - s["nv_step_down_pct"])
            if self.pct <= floor:
                self.pct = 0
        if not working:
            self.why = "stepping down after NVIDIA work" if cards else "no NVIDIA reading: stepping down"
        return self.pct
