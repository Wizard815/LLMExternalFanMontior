"""
Optional: what Argos says the GPUs are about to do.

GPU power and busy % only move once work has started. Argos knows earlier
and more clearly. fan-bridge reads one call, GET /api/schedule/status (Argos
with the builder; an API key with scheduler access "read" is enough):

  models    what is loaded or loading, on which cards, which apps use it
            and how many of its requests are running
  requests  every request in flight, with the app that sent it
  loading   models being loaded right now (and how many requests wait)
  queue     requests waiting for a model to load

From that this thread keeps, for the MI50s only:

  busy     a request is running or held, a model is loading, or requests
           wait in the queue for one: the fans don't step down mid-answer,
           and busy_floor_pct (if set) spins them up before the heat arrives
  idle     nothing loaded on these cards and nothing coming: the fans come
           down quickly
  per_card what each GPU holds (Argos card id -> sysfs card via argos_cards),
           for the dashboard

Which models count:
  - With the VRAM pool on, each model lists its cards. argos_cards names the
    Argos card ids that are these MI50s ("0=card1, 1=card2", or just "0,1").
    Empty: every card on this machine (ids without a "node:" prefix).
  - Without the pool (no cards listed), argos_models (comma list of name
    fragments) decides; empty = every model.

Older Argos, or llama-swap, has no /api/schedule/status: then GET /running
(+ /api/inflight when there) is used, with argos_models only.

Off when argos_url is empty. If Argos can't be reached the loop falls back to
the GPUs' own power/busy readings, as if this were off.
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
    "apps": [],             # apps with a request running on these GPUs
    "queued": 0,            # requests waiting for a model to load
    "per_card": {},         # sysfs card (or "argos N") -> [{"model", "state", "apps", "busy"}]
    "source": None,         # "schedule" | "running"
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
        out["apps"] = list(_state["apps"])
        out["per_card"] = {k: [dict(m) for m in v] for k, v in _state["per_card"].items()}
    return out


def _matches(name: str, wanted: list) -> bool:
    if not wanted:
        return True
    n = (name or "").lower()
    return any(w in n for w in wanted)


def wanted_list(s: dict) -> list:
    return [w.strip().lower() for w in (s.get("argos_models") or "").split(",") if w.strip()]


def card_map(s: dict):
    """argos_cards -> {argos card id: sysfs card name or None}, or None (= every local card)."""
    out = {}
    for part in (s.get("argos_cards") or "").replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        aid, _, local = part.partition("=")
        out[aid.strip()] = local.strip() or None
    return out or None


def summarize(running: dict, inflight, wanted: list) -> dict:
    """Older Argos / llama-swap: /running and /api/inflight bodies -> the facts.
    inflight is None when the server has no /api/inflight (llama-swap)."""
    models = [{"model": m.get("model") or m.get("name") or "?", "state": str(m.get("state") or "?")}
              for m in (running or {}).get("running") or [] if isinstance(m, dict)]
    models = [m for m in models if _matches(m["model"], wanted)]
    reqs = [r for r in ((inflight or {}).get("requests") or []) if isinstance(r, dict) and _matches(r.get("model"), wanted)]
    loading = [m["model"] for m in models if m["state"] == "starting"]
    live = [m for m in models if m["state"] in ("starting", "ready")]
    busy = bool(reqs) or bool(loading)
    return {
        "source": "running",
        "models": models,
        "inflight": len(reqs),
        "inflight_models": sorted({r.get("model") or "?" for r in reqs}),
        "loading": loading,
        "queued": 0,
        "busy": busy,
        "idle": not busy and not live,
        "has_inflight_api": inflight is not None,
        "per_card": {},
    }


def summarize_status(st: dict, s: dict) -> dict:
    """Argos's /api/schedule/status -> the facts, counting only these GPUs."""
    cmap, wanted = card_map(s), wanted_list(s)

    def ours(card: str) -> bool:
        card = str(card)
        return card in cmap if cmap is not None else ":" not in card

    rows = [m for m in st.get("models") or [] if isinstance(m, dict)]
    mine = {}
    for m in rows:
        cards = [str(c) for c in m.get("cards") or []]
        hit = any(ours(c) for c in cards) if cards else _matches(m.get("id"), wanted)
        if hit and m.get("state") not in ("stopped", "shutdown"):
            mine[m.get("id")] = {"model": m.get("id") or "?", "state": str(m.get("state") or "?"),
                                 "apps": list(m.get("apps") or []), "busy": int(m.get("busy") or 0),
                                 "cards": [c for c in cards if ours(c)] if cards else []}
    pool_cards = {str(c) for m in rows for c in (m.get("cards") or [])}

    def model_ours(mid) -> bool:
        if mid in mine:
            return True
        m = next((r for r in rows if r.get("id") == mid), None)
        if m and m.get("cards"):
            return any(ours(c) for c in m["cards"])
        return not pool_cards and _matches(mid, wanted)   # pool off: names decide; pool on but unplaced: not ours

    reqs = [r for r in st.get("requests") or [] if isinstance(r, dict) and model_ours(r.get("model"))]
    loading = [w for w in st.get("loading") or [] if isinstance(w, dict) and model_ours(w.get("model"))]
    queued = [q for q in st.get("queue") or [] if isinstance(q, dict) and model_ours(q.get("model"))]
    busy = bool(reqs or loading or queued)
    live = [m for m in mine.values() if m["state"] in ("starting", "ready")]

    per_card = {}
    for m in mine.values():
        for c in m["cards"]:
            local = (cmap or {}).get(c) or f"argos {c}"
            per_card.setdefault(local, []).append({k: m[k] for k in ("model", "state", "apps", "busy")})
    apps = sorted({r.get("app") or r.get("key") or "?" for r in reqs})
    return {
        "source": "schedule",
        "models": list(mine.values()),
        "inflight": len(reqs),
        "inflight_models": sorted({r.get("model") or "?" for r in reqs}),
        "apps": apps,
        "loading": sorted({w.get("model") or "?" for w in loading}),
        "queued": len(queued),
        "busy": busy,
        "idle": not busy and not live,
        "has_inflight_api": True,
        "per_card": per_card,
    }


def _get(base: str, path: str):
    headers = {"Authorization": f"Bearer {API_KEY}"} if API_KEY else {}
    r = requests.get(base.rstrip("/") + path, headers=headers, timeout=TIMEOUT_SEC)
    if r.status_code == 404:
        return None
    if r.status_code == 401:
        raise RuntimeError("Argos said 401: set ARGOS_API_KEY to one of its API keys")
    if r.status_code == 403:
        raise RuntimeError("Argos said 403: give the key scheduler access \"read\" (Settings -> Security)")
    r.raise_for_status()
    return r.json()


def poll_once(base: str, s: dict) -> dict:
    st = _get(base, "/api/schedule/status")
    if isinstance(st, dict) and "models" in st:
        if st.get("connected") is False:
            raise RuntimeError(f"Argos is up but its engine isn't: {st.get('error') or '?'}")
        return summarize_status(st, s)
    running = _get(base, "/running")
    if running is None:
        raise RuntimeError("no /api/schedule/status or /running there: is argos_url pointing at Argos?")
    return summarize(running, _get(base, "/api/inflight"), wanted_list(s))


def fresh() -> dict:
    """The facts if they are recent and Argos is on and reachable, else {}."""
    with _lock:
        if not (_state["enabled"] and _state["ok"] and _state["ts"]) or time.time() - _state["ts"] > STALE_SEC:
            return {}
        return {"busy": _state["busy"], "idle": _state["idle"], "inflight": _state["inflight"],
                "models": [m["model"] for m in _state["models"]], "loading": list(_state["loading"]),
                "queued": _state["queued"], "apps": list(_state["apps"])}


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
            facts = poll_once(url, s)
            with _lock:
                _state.update(enabled=True, ok=True, error=None, ts=time.time(), **facts)
            if was_ok is not True:
                log(f"Argos: watching {url} for model loads and requests.")
            desc = ", ".join(f"{m['model']} ({m['state']})" for m in facts["models"]) or "nothing loaded on these GPUs"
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
