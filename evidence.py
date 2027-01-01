"""
Evidence recorder: keeps what happened on disk so a crash or reboot does not
take it with it (the container's own state, the host syslog and the RAM-disk
container logs all can).

/data/evidence/samples-YYYY-MM-DD.jsonl   one JSON line every evidence_sec:
    every GPU (edge/junction/HBM temp, power, cap, busy, VRAM, core and memory
    clock, perf level, heat-ease level), the fan state (asked-for minimum,
    phase, cap, iLO's fan readings) and Argos (models per card, requests in
    flight and which apps sent them)
/data/evidence/events-YYYY-MM-DD.log      every fan-bridge log line

Each write is flushed and fsynced by a background thread, so at most the last
sample is lost when the host dies. Days older than today are gzipped; days
older than evidence_keep_days are deleted.
"""

import glob
import gzip
import json
import os
import queue
import shutil
import threading
import time

DIR = os.environ.get("EVIDENCE_DIR", "/data/evidence")
_q = queue.Queue(maxsize=5000)
_started = False
_last_sample = 0.0


def _day(ts):
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def _iso(ts):
    lt = time.localtime(ts)
    return time.strftime("%Y-%m-%dT%H:%M:%S", lt) + f".{int(ts * 10) % 10}" + time.strftime("%z", lt)


def _put(kind, ts, text):
    global _started
    if not _started:
        _started = True
        threading.Thread(target=_writer, daemon=True, name="evidence").start()
    try:
        _q.put_nowait((kind, ts, text))
    except queue.Full:
        pass        # the disk is stuck; the fan loop must never wait on it


def event(line: str, ts=None):
    ts = ts or time.time()
    _put("events", ts, f"{_iso(ts)} {line}")


def _rnd(v, n=1):
    return round(v, n) if isinstance(v, (int, float)) else v


def build_sample(ts, gpus, cards, heat, fan, argos) -> dict:
    """Pure: one sample line from what the loop already has. cards are
    power.cards() rows (cap, clocks, perf level), joined to gpus by PCI id."""
    by_pci = {c.get("pci"): c for c in cards or []}
    rows = []
    for g in gpus or []:
        c = by_pci.get(g.get("pci"), {})
        rows.append({
            "card": g.get("card"), "pci": g.get("pci"),
            "edge": _rnd(g.get("edge_c")), "junction": _rnd(g.get("junction_c")), "hbm": _rnd(g.get("memory_c")),
            "w": _rnd(g.get("power_w")), "cap_w": c.get("cap_w"), "busy": g.get("busy_pct"),
            "vram_mib": c.get("vram_used_mib"),
            "sclk": c.get("sclk_mhz"), "mclk": _rnd(g.get("mclk_mhz") or c.get("mclk_mhz"), 0),
            "perf": c.get("perf_level"),
            "heat": (heat or {}).get(g.get("pci"), {}).get("level", 0),
        })
    a = argos or {}
    return {
        "ts": round(ts, 1), "t": _iso(ts), "gpus": rows, "fan": fan,
        "argos": {k: a.get(k) for k in ("ok", "idle", "inflight", "inflight_models", "apps", "loading",
                                         "queued", "per_card", "error") if a.get(k) not in (None, [], {}, 0, "")},
    }


def sample(ts, gpus, cards, heat, fan, argos, every: float):
    global _last_sample
    if ts - _last_sample < every:
        return
    _last_sample = ts
    _put("samples", ts, json.dumps(build_sample(ts, gpus, cards, heat, fan, argos), separators=(",", ":")))


def _path(kind, ts):
    return os.path.join(DIR, f"{kind}-{_day(ts)}.{'jsonl' if kind == 'samples' else 'log'}")


def housekeep(keep_days: int, now=None):
    """gzip finished days, drop old ones."""
    now = now or time.time()
    today = _day(now)
    cutoff = _day(now - keep_days * 86400)
    for p in glob.glob(os.path.join(DIR, "*-????-??-??.*")):
        base = os.path.basename(p)
        day = base.split("-", 1)[1][:10]
        try:
            if day < cutoff:
                os.remove(p)
            elif day < today and not p.endswith(".gz"):
                with open(p, "rb") as src, gzip.open(p + ".gz", "wb") as dst:
                    shutil.copyfileobj(src, dst)
                os.remove(p)
        except OSError:
            pass


def _writer():
    files = {}
    last_house = 0.0
    while True:
        kind, ts, text = _q.get()
        try:
            os.makedirs(DIR, exist_ok=True)
            path = _path(kind, ts)
            f = files.get(kind)
            if f is None or f.name != path:
                if f:
                    f.close()
                f = files[kind] = open(path, "a", encoding="utf-8")
            f.write(text + "\n")
            if _q.empty():          # batch a burst, then make it durable
                for fh in files.values():
                    fh.flush()
                    os.fsync(fh.fileno())
            if time.time() - last_house > 3600:
                last_house = time.time()
                import config
                # A past day's file may still be open here (no event since
                # midnight): close it first, so its last lines are in the file
                # that gets gzipped and nothing is written to it afterwards.
                today = _day(time.time())
                for k in [k for k, fh in files.items() if today not in os.path.basename(fh.name)]:
                    files.pop(k).close()
                housekeep(config.load().get("evidence_keep_days", 30))
        except Exception:
            time.sleep(5)
