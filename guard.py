"""Thermal guard: an optional last line of defence behind the fan curve.

When any GPU's junction reaches guard_limit_c (or HBM reaches guard_memory_c, or the junction
is within guard_rise_c of the limit and rose that much in a second), the guard restarts
(or stops) the containers listed in guard_containers, so a runaway inference
job is cut off even if the fans cannot keep up. It is meant for engines that
can be started again on demand (e.g. Argos sidecars: a restart kills the
running model but keeps the container's sshd, so the next request can load it
again once the card has cooled).

Off by default (guard_enabled). It needs GUARD_DOCKER_URL pointing at a Docker
socket proxy that allows only POST /containers/<name>/(stop|restart|kill) (see
docker-compose.yml: fan-bridge-docker-proxy with POST=1, ALLOW_RESTARTS=1 and
CONTAINERS=0 - the proxy checks POST first, and CONTAINERS=1 would open every
/containers path, create and exec included). Without it the guard only logs.
Listing containers is refused by that proxy, so the guard acts on every named
container; a restart starts a stopped one, so list only always-on containers.

After a trip it waits guard_cooldown_sec before it can trip again, and it does
not trip again until the card has dropped below the limit (no restart loops).
"""
import json
import os
import re
import threading
import urllib.error
import urllib.request

RISE_SEC = 1.0
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
DOCKER_URL = os.environ.get("GUARD_DOCKER_URL", "").rstrip("/")


def clean_names(value) -> list:
    """List of container names from a list or a comma/space separated string."""
    if isinstance(value, str):
        value = re.split(r"[,\s]+", value)
    out = []
    for v in value or []:
        v = str(v).strip()
        if v and NAME_RE.match(v) and v not in out:
            out.append(v)
    return out[:16]


def hot_cards(gpus: list, limit: float, mem_limit=None) -> list:
    """[(card, temp_c)] for every GPU whose junction is at or above limit, or
    whose HBM is at or above mem_limit (None: junction only)."""
    out = []
    for g in gpus:
        name = g.get("card") or g.get("name") or "?"
        j, m = g.get("junction_c"), g.get("memory_c")
        if j is not None and j >= limit:
            out.append((name, j))
        elif mem_limit is not None and m is not None and m >= mem_limit:
            out.append((name, m))
    return out


def _docker(method: str, path: str, timeout: float = 30):
    req = urllib.request.Request(DOCKER_URL + path, method=method, data=b"" if method == "POST" else None)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body = r.read()
        return json.loads(body) if body else None


class Guard:
    def __init__(self, docker=None, background=False):
        """background: do the Docker calls on their own thread, so a hung
        container cannot stop the fan loop while a card is at its limit."""
        self._docker = docker or _docker
        self.background = background
        self._acting = False
        self.last_trip_ts = 0.0
        self.armed = True            # re-armed once every card is back below the limit
        self.trips = 0
        self.last_result = None
        self.recent = {}             # card -> [(time, junction)] of the last RISE_SEC

    def _rising(self, gpus: list, s: dict, now: float) -> list:
        """Cards close under the limit and climbing so fast that waiting for the
        limit would be too late: within guard_rise_c of it, and up by at least
        that much in the last second."""
        jump, out = s.get("guard_rise_c") or 0, []
        for g in gpus:
            name = g.get("card") or g.get("name") or "?"
            j = g.get("junction_c")
            if j is None:
                continue
            pts = [(t, v) for t, v in self.recent.get(name, []) if now - t <= RISE_SEC] + [(now, j)]
            self.recent[name] = pts
            if jump and j >= s["guard_limit_c"] - jump and j - min(v for _, v in pts) >= jump:
                out.append((name, j))
        return out

    def state(self, s: dict) -> dict:
        return {"guard_enabled": s["guard_enabled"], "guard_trips": self.trips,
                "guard_armed": self.armed, "guard_last_trip_ts": self.last_trip_ts or None,
                "guard_last_result": self.last_result,
                "guard_proxy": bool(DOCKER_URL)}

    def _running(self, names: list) -> list:
        """Which of names are running right now, when the proxy allows listing
        (CONTAINERS=1); with the restart-only proxy (403) every name counts."""
        flt = json.dumps({"name": names, "status": ["running"]})
        try:
            rows = self._docker("GET", "/containers/json?filters=" + urllib.request.quote(flt))
        except urllib.error.HTTPError as e:
            if e.code == 403:
                return list(names)
            raise
        found = set()
        for row in rows or []:
            for n in row.get("Names", []):
                found.add(n.lstrip("/"))
        return [n for n in names if n in found]

    def _hit(self, names: list, action: str) -> list:
        """All at once and with no grace period (t=0 kills at once): at the
        limit the load has to be gone before the card drops off the bus."""
        done, errors = [], []

        def one(n):
            try:
                self._docker("POST", f"/containers/{n}/{action}?t=0")
                done.append(n)
            except urllib.error.HTTPError as e:
                if e.code != 404:          # 404: no such container, skip it
                    errors.append(e)
            except (urllib.error.URLError, OSError, ValueError) as e:
                errors.append(e)

        threads = [threading.Thread(target=one, args=(n,), daemon=True) for n in names]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=35)
        if errors:
            raise errors[0]
        return sorted(done, key=names.index)

    def check(self, gpus: list, s: dict, now: float, log) -> None:
        if not s.get("guard_enabled"):
            self.armed = True
            return
        rising = self._rising(gpus, s, now)
        hot = hot_cards(gpus, s["guard_limit_c"], s.get("guard_memory_c"))
        hot += [c for c in rising if c[0] not in {n for n, _ in hot}]
        if not hot:
            self.armed = True
            return
        if not self.armed or now - self.last_trip_ts < s["guard_cooldown_sec"]:
            return
        self.armed, self.last_trip_ts = False, now
        self.trips += 1
        cards = ", ".join(f"{c} {t:.0f}C" for c, t in hot)
        names, action = s["guard_containers"], s["guard_action"]
        if not names:
            self.last_result = f"{cards}: no guard_containers set, nothing to do"
            log(f"Thermal guard: {self.last_result}.")
            return
        if not DOCKER_URL:
            self.last_result = f"{cards}: would {action} {', '.join(names)} (GUARD_DOCKER_URL not set)"
            log(f"Thermal guard: {self.last_result}.")
            return
        if self.background:
            if self._acting:               # the last trip's calls are still running
                return
            self._acting = True
            self.last_result = f"{cards}: {action} {', '.join(names)} in progress"
            threading.Thread(target=self._act, args=(cards, list(names), action, s, log),
                             daemon=True, name="thermal-guard").start()
            return
        self._act(cards, names, action, s, log)

    def _act(self, cards: str, names: list, action: str, s: dict, log) -> None:
        try:
            targets = self._running(names)
            done = self._hit(targets, action)
            self.last_result = (f"{cards} (limits {s['guard_limit_c']:.0f}C junction / {s.get('guard_memory_c') or '-'}C HBM): {action} "
                                f"{', '.join(done) if done else 'nothing (none of ' + ', '.join(names) + ' running)'}")
        except (urllib.error.URLError, OSError, ValueError) as e:
            self.last_result = f"{cards}: {action} failed: {e}"[:300]
        finally:
            self._acting = False
        log(f"Thermal guard: {self.last_result}.")
