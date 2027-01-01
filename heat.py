"""
Heat ease: takes the speed tweaks off an MI50 when the fans are not keeping it
cool, and puts them back once it has been cool for a while under load.

Why: perf.py's "high" pins the core clock at its top DPM state. With the
minimum clock pinned, the card's own power limiter (power1_cap) and thermal
throttle have no lower clock to fall back to, so a pinned card can run well
over its cap (219 W on a 178 W cap on 2026-12-06) and keep heating until it
hangs. The HBM overclock (mclk.py) adds memory heat on top.

Steps, per card (one step at a time, each held at least heat_after_sec):

  0  normal   whatever perf.py / mclk.py set (high + overclock)
  1  unpin    perf level "manual" with every core level allowed: the power
              limiter and thermal throttle can lower clocks again
  2  no OC    also drop the top memory state (the overclocked one) from
              pp_dpm_mclk; the card runs at its next state until relaxed
  3+ core -N  also drop the N top core states from pp_dpm_sclk, one more at a
              time, to hold the junction near heat_core_c without stopping work

A card steps up when it is "strained": junction >= heat_junction_c or HBM >=
heat_memory_c for heat_after_sec while the fans are already uncapped (the fan
cap released, so more fan was tried), or immediately at heat_hard_junction_c /
heat_hard_memory_c whatever the fans do. It steps back down one level after
heat_relax_sec below heat_relax_junction_c and heat_relax_memory_c, and goes
straight back to normal once the card is idle and cool.

The core steps are for the junction only and do not wait for the fans: from
heat_core_c one step every heat_core_step_sec; at CORE_URGENT_C above it (95),
straight down to the lowest core state. A core step comes
back after CORE_RELAX_SEC at CORE_RELAX_C or more below heat_core_c.
heat_core_c = 0 turns them off.

Clock masks only (pp_dpm_sclk / pp_dpm_mclk), never a pp_table write: masks
are safe under load, a table write is not. While a card is eased perf.py
leaves it alone (perf._held); power.py's own clock limit on a card is kept
(we only add the memory mask on top of it).

Guard (guard.py) is the step after 2: it restarts the engine containers.
"""

import os
import time

LEVEL_NAMES = {0: "normal", 1: "unpinned", 2: "no overclock"}
MEM_TOP = 2            # the last level without a core step
CORE_URGENT_C = 2      # this far over heat_core_c: emergency, no waiting
CORE_FLOOR = 8         # drop this many core states: only the lowest is left
CORE_RELAX_C = 4       # this far under heat_core_c ...
CORE_RELAX_SEC = 10    # ... for this long: give one core step back


def level_name(level: int) -> str:
    return LEVEL_NAMES.get(level) or f"core -{level - MEM_TOP}"

held = {}        # pci -> level (>0) while eased; read by perf._held


def held_cards() -> set:
    # list(): the web thread reads this while the fan loop changes it
    return {p for p, lvl in list(held.items()) if lvl > 0}


def _strained(g: dict, s: dict, hard: bool) -> bool:
    j, m = g.get("junction_c"), g.get("memory_c")
    jl = s["heat_hard_junction_c"] if hard else s["heat_junction_c"]
    ml = s["heat_hard_memory_c"] if hard else s["heat_memory_c"]
    return (j is not None and j >= jl) or (m is not None and m >= ml)


def _cool(g: dict, s: dict) -> bool:
    j, m = g.get("junction_c"), g.get("memory_c")
    return ((j is None or j < s["heat_relax_junction_c"])
            and (m is None or m < s["heat_relax_memory_c"]))


class Card:
    def __init__(self):
        self.level = 0
        self.strain_since = None   # strained (with fans uncapped) since
        self.cool_since = None
        self.changed_ts = 0.0
        self.failed_ts = None      # last time the write to the card failed


class HeatEase:
    """decide() is pure (unit-tested); apply_level() does the sysfs writes."""

    def __init__(self, writer=None):
        self.cards = {}            # pci -> Card
        self.writer = writer or apply_level
        self.events = 0

    def decide(self, g: dict, s: dict, now: float, fans_uncapped: bool, busy: bool):
        """-> (new_level, why) or None when nothing changes."""
        c = self.cards.setdefault(g.get("pci") or g.get("card") or "?", Card())
        top = MEM_TOP
        j, core_c = g.get("junction_c"), s.get("heat_core_c") or 0
        if core_c and j is not None and j >= core_c:
            c.cool_since = None
            c.strain_since = c.strain_since or now
            if j >= core_c + CORE_URGENT_C:
                if c.level < MEM_TOP + CORE_FLOOR:
                    return MEM_TOP + CORE_FLOOR, _why(g, "emergency: lowest core clock")
                return None
            if c.level < MEM_TOP + s["heat_core_max_steps"] and now - c.changed_ts >= s["heat_core_step_sec"]:
                return c.level + 1, _why(g, "core clock down")
            return None
        hard = _strained(g, s, hard=True)
        soft = _strained(g, s, hard=False) and fans_uncapped
        if hard or soft:
            c.cool_since = None
            c.strain_since = c.strain_since or now
            if c.level < top and (hard or now - c.strain_since >= s["heat_after_sec"]) \
                    and now - c.changed_ts >= s["heat_after_sec"]:
                why = _why(g, "hard limit" if hard else "fans uncapped and still hot")
                return c.level + 1, why
            return None
        c.strain_since = None
        if c.level == 0:
            c.cool_since = None
            return None
        if c.level > MEM_TOP and core_c and busy:
            if j is not None and j > core_c - CORE_RELAX_C:
                c.cool_since = None
                return None
            c.cool_since = c.cool_since or now
            if now - c.cool_since >= CORE_RELAX_SEC and now - c.changed_ts >= CORE_RELAX_SEC:
                return c.level - 1, _why(g, "core clock back up")
            return None
        if not _cool(g, s):
            c.cool_since = None
            return None
        c.cool_since = c.cool_since or now
        if not busy:
            return 0, _why(g, "idle and cool")
        if now - c.cool_since >= s["heat_relax_sec"] and now - c.changed_ts >= s["heat_relax_sec"]:
            return c.level - 1, _why(g, f"cool for {s['heat_relax_sec']:.0f}s")
        return None

    def commit(self, key: str, level: int, now: float):
        c = self.cards.setdefault(key, Card())
        c.level, c.changed_ts, c.cool_since = level, now, None
        if level == 0:
            c.strain_since = None

    def update(self, gpus: list, s: dict, now: float, fans_uncapped: bool, busy: bool, log) -> dict:
        if not s.get("heat_enabled"):
            for pci in list(held_cards()):
                if self._may_write(pci, now, s):
                    self._set(pci, 0, now, "heat ease off", log)
            return {"heat": {}}
        for g in gpus:
            pci = g.get("pci")
            if not pci or pci not in _vega_pcis():
                continue
            d = self.decide(g, s, now, fans_uncapped, busy)
            if d and self._may_write(pci, now, s):
                self._set(pci, d[0], now, d[1], log, card=g.get("card"))
        return {"heat": {p: {"level": c.level, "name": level_name(c.level)} for p, c in self.cards.items()}}

    def _may_write(self, pci, now, s) -> bool:
        """False for heat_after_sec after a write that failed (a read-only /gpu
        mount, a card that is gone): the loop asks 10x a second, and every try
        is a log line that goes to disk."""
        failed = self.cards.get(pci, Card()).failed_ts
        return failed is None or not 0 <= now - failed < s["heat_after_sec"]

    def _set(self, pci, level, now, why, log, card=None):
        import power
        c = self.cards.setdefault(pci, Card())
        old = c.level
        with power.write_lock:     # /api/power must not see the card half changed
            try:
                self.writer(pci, level)
            except OSError as e:
                c.failed_ts = now
                log(f"Heat ease {card or pci}: could not set {level_name(level)}: {e}")
                return
            c.failed_ts = None
            self.commit(pci, level, now)
            if level:
                held[pci] = level
            else:
                held.pop(pci, None)
        self.events += 1
        arrow = "↑" if level > old else "↓"
        log(f"Heat ease {card or pci} {arrow} {level_name(level)} ({why}).")

    def release(self):
        for pci in list(held_cards()):
            try:
                self.writer(pci, 0)
            except OSError:
                pass
            held.pop(pci, None)


def _why(g, text):
    parts = []
    if g.get("junction_c") is not None:
        parts.append(f"junction {g['junction_c']:.0f}°C")
    if g.get("memory_c") is not None:
        parts.append(f"HBM {g['memory_c']:.0f}°C")
    return f"{', '.join(parts)}; {text}"


_pcis = {"ts": 0.0, "set": set()}


def _vega_pcis() -> set:
    """Mounted MI50 PCI ids, re-read every 30 s (the loop runs 10x a second)."""
    import power
    if time.time() - _pcis["ts"] > 30:
        _pcis["set"], _pcis["ts"] = {c["pci"] for c in power.cards()}, time.time()
    return _pcis["set"]


def _w(path, value):
    with open(path, "w") as f:
        f.write(value)


def apply_level(pci: str, level: int) -> None:
    import perf
    import power
    c = next((c for c in power.cards() if c["pci"] == pci), None)
    if c is None:
        raise OSError(f"{pci} not mounted")
    dev = c["_dev"]
    level_path = os.path.join(dev, "power_dpm_force_performance_level")
    mclk = power.parse_dpm(power._read(os.path.join(dev, "pp_dpm_mclk")))
    limited = pci in power.held_cards()
    sclk = power.parse_dpm(power._read(os.path.join(dev, "pp_dpm_sclk")))
    cores = [i for i, mhz, _ in sclk if not limited or mhz <= power.limits.get(pci, mhz)] or [0]
    drop = max(0, level - MEM_TOP)
    if drop:
        cores = cores[:max(1, len(cores) - drop)]
    if level == 0:
        if limited:      # power.py owns the core mask; put its own back, and the memory states
            if sclk:     # no table read: leave its mask as it is
                _w(os.path.join(dev, "pp_dpm_sclk"), " ".join(str(i) for i in cores))
            _w(os.path.join(dev, "pp_dpm_mclk"), " ".join(str(i) for i, _, _ in mclk))
        else:
            # What the card had before (the host may pin "high"); with
            # perf-on-demand on, perf.py writes its own on its next cycle.
            _w(level_path, power.prior_level(pci))
            perf.forget()
        return
    power.remember_level(c)
    _w(level_path, "manual")
    if sclk or drop:
        _w(os.path.join(dev, "pp_dpm_sclk"), " ".join(str(i) for i in cores))
    keep = [i for i, _, _ in mclk]
    if level >= 2 and len(keep) > 1:
        keep = keep[:-1]
    _w(os.path.join(dev, "pp_dpm_mclk"), " ".join(str(i) for i in keep))
