"""
Optional: what the model server says the GPUs are about to do.

GPU power and busy % only move once work has started. Argos (or llama-swap,
which has the same /running) knows a little earlier and a lot more clearly:

  GET /running        {"running": [{"model": ..., "state": "starting|ready|stopping|..."}]}
  GET /api/inflight   {"requests": [{"model": ..., ...}]}   (Argos only)

From those this thread keeps three facts the fan loop uses:

  busy   a request is in flight, or a model is starting (loading). The fans
         don't step down mid-answer, and busy_floor_pct (if set) spins them
         up before the heat arrives.
  idle   nothing is loaded and nothing is in flight. Hold is skipped and the
         fans come down every idle_step_down_sec.
  models what is loaded, for the dashboard.

Off when argos_url is empty. If Argos can't be reached the loop falls back to
the GPUs' own power/busy readings, as if this were off.

argos_models narrows it to the models that run on these GPUs (comma list of
name fragments, case-insensitive). Without it, a model on another machine or
card (a GPU node, the P4) counts too.
"""

import os
import threading
import time

import requests

import config

API_KEY = os.environ.get("ARGOS_API_KEY", "").strip()
STALE_SEC = 15          # older than this and the facts are ignored
TIMEOUT_SEC = 3

_lock = threading.Lock()
_state = {
    "enabled": False,
    "ok": False,
    "error": None,
    "ts": None,             # last good read
    "models": [],           # [{"model", "state"}] that match argos_models
    "inflight": 0,          # requests in flight to matching models
    "inflight_models": [],
    "loading": [],          # models starting right now
    "busy": False,
    "idle": False,
    "has_inflight_api": None,   # False on plain llama-swap
}


def snapshot() -> dict:
    with _lock:
        out = dict(_state)
        out["models"] = [dict(m) for m in _state["models"]]
        out["inflight_models"] = list(_state["inflight_models"])
        out["loading"] = list(_state["loading"])
    return out


def _matches(name: str, wanted: list) -> bool:
    if not wanted:
        return True
    n = (name or "").lower()
    return any(w in n for w in wanted)


def wanted_list(s: dict) -> list:
    return [w.strip().lower() for w in (s.get("argos_models") or "").split(",") if w.strip()]


def summarize(running: dict, inflight, wanted: list) -> dict:
    """Pure: Argos's /running and /api/inflight bodies -> the facts above.
    inflight is None when the server has no /api/inflight (llama-swap)."""
    models = [{"model": m.get("model") or m.get("name") or "?", "state": str(m.get("state") or "?")}
              for m in (running or {}).get("running") or [] if isinstance(m, dict)]
    models = [m for m in models if _matches(m["model"], wanted)]
    reqs = [r for r in ((inflight or {}).get("requests") or []) if isinstance(r, dict) and _matches(r.get("model"), wanted)]
    loading = [m["model"] for m in models if m["state"] == "starting"]
    live = [m for m in models if m["state"] in ("starting", "ready")]
    busy = bool(reqs) or bool(loading)
    return {
        "models": models,
        "inflight": len(reqs),
        "inflight_models": sorted({r.get("model") or "?" for r in reqs}),
        "loading": loading,
        "busy": busy,
        "idle": not busy and not live,
        "has_inflight_api": inflight is not None,
    }


def _get(base: str, path: str):
    headers = {"Authorization": f"Bearer {API_KEY}"} if API_KEY else {}
    r = requests.get(base.rstrip("/") + path, headers=headers, timeout=TIMEOUT_SEC)
    if r.status_code == 404:
        return None
    if r.status_code == 401:
        raise RuntimeError("Argos said 401: set ARGOS_API_KEY to one of its API keys")
    r.raise_for_status()
    return r.json()


def poll_once(base: str, wanted: list) -> dict:
    running = _get(base, "/running")
    if running is None:
        raise RuntimeError("no /running there: is argos_url pointing at Argos or llama-swap?")
    inflight = _get(base, "/api/inflight")
    return summarize(running, inflight, wanted)


def fresh() -> dict:
    """The facts if they are recent and Argos is on and reachable, else {}."""
    with _lock:
        if not (_state["enabled"] and _state["ok"] and _state["ts"]) or time.time() - _state["ts"] > STALE_SEC:
            return {}
        return {"busy": _state["busy"], "idle": _state["idle"], "inflight": _state["inflight"],
                "models": [m["model"] for m in _state["models"]], "loading": list(_state["loading"])}


def run_forever(log) -> None:
    was_ok, last_err, last_desc = None, None, None
    while True:
        s = config.load()
        url = (s.get("argos_url") or "").strip()
        if not url:
            with _lock:
                _state.update(enabled=False, ok=False, error=None, busy=False, idle=False)
            was_ok = None
            time.sleep(2)
            continue
        try:
            facts = poll_once(url, wanted_list(s))
            with _lock:
                _state.update(enabled=True, ok=True, error=None, ts=time.time(), **facts)
            if was_ok is not True:
                log(f"Argos: watching {url} for model loads and requests.")
            desc = ", ".join(f"{m['model']} ({m['state']})" for m in facts["models"]) or "nothing loaded"
            if desc != last_desc:
                log(f"Argos: {desc}.")
                last_desc = desc
            was_ok, last_err = True, None
        except Exception as e:
            err = str(e)[:200]
            with _lock:
                _state.update(enabled=True, ok=False, error=err)
            if was_ok is not False or err != last_err:
                log(f"Argos unreachable ({err}); using the GPUs' own load readings.")
            was_ok, last_err = False, err
        time.sleep(s.get("argos_poll_sec") or 2)
