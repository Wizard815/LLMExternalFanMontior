"""
GPU fans for the fan tiers (assist.py): a fan on each MI50, driven by an
ESP32 running the same firmware as the JBOD fans (esp32/jbod_fans, its
POST /set?pct=&ttl=&fs= API). With assist_enabled and gpu_fans_host set, the
fan curve drives these fans and iLO's chassis fans become the assist.

Fail-safe, twice over:
- every send carries ttl and fs: if the ESP32 stops hearing from fan-bridge
  for ttl seconds it runs the fans at gpu_fans_failsafe_pct (100) by itself
- while the ESP32 can't be reached the loop drops the tiers and drives iLO
  from the curve again, as if assist were off

All GPU fans get the same speed (the hottest card's). The ESP32 drives up to
three fans on one PWM line.

GPU_FANS_TOKEN (falls back to JBOD_TOKEN) goes in the X-Token header.
"""

import json
import os
import queue
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import config

TOKEN = os.environ.get("GPU_FANS_TOKEN") or os.environ.get("JBOD_TOKEN", "")
FAILS_TO_DROP = 3            # sends in a row that fail before the tiers are dropped


def send(host: str, pct: int, ttl: int, failsafe: int, temp=None, timeout: float = 2.0) -> dict:
    q = {"pct": int(pct), "ttl": int(ttl), "fs": int(failsafe)}
    if temp is not None:
        q["t"] = f"{temp:.1f}"
    req = urllib.request.Request(f"http://{host}/set?{urllib.parse.urlencode(q)}", data=b"", method="POST",
                                 headers={"X-Token": TOKEN})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


class GpuFans:
    """request(pct) from the loop; run() sends on its own thread, at once on a
    change and every ttl/3 as a keep-alive. Results (on a change) come back
    through `results`: {"pct", "ok", "detect_ts", "t0", "t1"}."""

    def __init__(self, sender=send):
        self.sender = sender
        self.results = queue.Queue()
        self._want = None          # (pct, detect_ts, temp)
        self._cv = threading.Condition()
        self.fails = 0
        self.esp = None
        self.error = None
        self.ts = None
        self.sent = None           # last pct the ESP32 accepted

    def configured(self, s: dict) -> bool:
        return bool((s.get("gpu_fans_host") or "").strip())

    def link_ok(self) -> bool:
        return self.fails < FAILS_TO_DROP

    def request(self, pct: int, detect_ts=None, temp=None) -> None:
        with self._cv:
            self._want = (int(pct), detect_ts, temp)
            self._cv.notify()

    def snapshot(self) -> dict:
        return {"esp": self.esp, "ok": self.link_ok() and self.error is None, "error": self.error,
                "ts": self.ts, "sent_pct": self.sent}

    def run(self) -> None:
        last = None                # (pct, temp) last asked for
        while True:
            s = config.load()
            with self._cv:
                if self._want is None:
                    self._cv.wait(timeout=max(1.0, s["gpu_fans_ttl_sec"] / 3))
                want, self._want = self._want, None
            if not self.configured(s):
                self.fails, self.error = 0, None
                continue
            if want is not None:
                last = want
            if last is None:
                continue
            pct, detect_ts, temp = last
            t0 = time.time()
            try:
                self.esp = self.sender(s["gpu_fans_host"].strip(), max(pct, s["gpu_fans_min_pct"]),
                                       int(s["gpu_fans_ttl_sec"]), s["gpu_fans_failsafe_pct"], temp)
                ok, self.fails, self.error = True, 0, None
            except (OSError, urllib.error.URLError, ValueError) as e:
                ok, self.error = False, str(getattr(e, "reason", e))[:200]
                self.fails += 1
            t1 = time.time()
            self.ts = t1
            if ok:
                changed = pct != self.sent
                self.sent = pct
                if changed or want is not None:
                    self.results.put({"pct": pct, "ok": True, "detect_ts": detect_ts, "t0": t0, "t1": t1})
            elif want is not None:
                self.results.put({"pct": pct, "ok": False, "detect_ts": detect_ts, "t0": t0, "t1": t1})
                time.sleep(1)


DEFAULTS = {
    "gpu_fans_host": "",            # ESP32 for the GPU fans; empty = no GPU fans (no tiers)
    "gpu_fans_min_pct": 25,         # never below this while fan-bridge runs them
    "gpu_fans_failsafe_pct": 100,   # the ESP32 runs this when it stops hearing from us
    "gpu_fans_ttl_sec": 15,
}

SCHEMA = {
    "gpu_fans_host": (str, None, 120),
    "gpu_fans_min_pct": (int, 0, 100),
    "gpu_fans_failsafe_pct": (int, 30, 100),
    "gpu_fans_ttl_sec": (float, 5, 120),
}
