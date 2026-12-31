import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["SETTINGS_PATH"] = os.path.join(tempfile.mkdtemp(), "settings.json")

import config  # noqa: E402
import guard   # noqa: E402

S = {**config.DEFAULTS, "guard_enabled": True, "guard_limit_c": 95, "guard_cooldown_sec": 60,
     "guard_action": "restart", "guard_containers": ["quartz", "maya"]}
HOT = [{"card": "card1", "junction_c": 96.0}, {"card": "card3", "junction_c": 70.0}]
COOL = [{"card": "card1", "junction_c": 80.0}, {"card": "card3", "junction_c": 70.0}]


class FakeDocker:
    def __init__(self, running, list_allowed=True):
        self.running, self.calls, self.list_allowed = running, [], list_allowed

    def __call__(self, method, path, timeout=30):
        self.calls.append((method, path))
        if method == "GET":
            if not self.list_allowed:
                raise guard.urllib.error.HTTPError(path, 403, "Forbidden", {}, None)
            return [{"Names": ["/" + n]} for n in self.running]
        if "/missing/" in path:
            raise guard.urllib.error.HTTPError(path, 404, "Not Found", {}, None)
        return None


def _guard(running, url="http://proxy:2375"):
    guard.DOCKER_URL = url
    d = FakeDocker(running)
    return guard.Guard(docker=d), d


def test_clean_names():
    assert guard.clean_names("quartz, maya  llaminar") == ["quartz", "maya", "llaminar"]
    assert guard.clean_names(["ok", "bad name", "../x", "ok"]) == ["ok"]


def test_trips_once_restarts_only_running_and_rearms():
    g, d = _guard(["quartz"])
    logs = []
    g.check(HOT, S, 1000, logs.append)
    assert ("POST", "/containers/quartz/restart?t=10") in d.calls
    assert not any("maya" in p for m, p in d.calls if m == "POST")
    assert g.trips == 1 and not g.armed
    g.check(HOT, S, 2000, logs.append)            # still hot: no restart loop
    assert g.trips == 1
    g.check(COOL, S, 2001, logs.append)           # cooled: re-armed
    assert g.armed
    g.check(HOT, S, 2002, logs.append)            # hot again after cooldown: trips
    assert g.trips == 2


def test_cooldown_blocks_quick_retrip():
    g, _ = _guard(["quartz"])
    g.check(HOT, S, 1000, print)
    g.check(COOL, S, 1001, print)
    g.check(HOT, S, 1010, print)                  # re-armed but within 60 s
    assert g.trips == 1


def test_off_and_no_proxy():
    g, d = _guard(["quartz"])
    g.check(HOT, {**S, "guard_enabled": False}, 1000, print)
    assert g.trips == 0 and not d.calls
    g, d = _guard(["quartz"], url="")
    logs = []
    g.check(HOT, S, 1000, logs.append)
    assert g.trips == 1 and not d.calls and "would restart" in logs[0]


def test_settings_validation():
    s = config.save({"guard_enabled": "on", "guard_limit_c": 200, "guard_action": "stop",
                     "guard_containers": "quartz,llaminar"})
    assert s["guard_enabled"] is True and s["guard_limit_c"] == 110
    assert s["guard_action"] == "stop" and s["guard_containers"] == ["quartz", "llaminar"]
    try:
        config.save({"guard_action": "rm"})
        assert False, "bad action accepted"
    except ValueError:
        pass


def test_restart_only_proxy_acts_on_all_names_and_skips_missing():
    guard.DOCKER_URL = "http://proxy:2375"
    d = FakeDocker([], list_allowed=False)
    g = guard.Guard(docker=d)
    logs = []
    g.check(HOT, {**S, "guard_containers": ["quartz", "missing", "maya"]}, 1000, logs.append)
    posts = [p for m, p in d.calls if m == "POST"]
    assert posts == ["/containers/quartz/restart?t=10", "/containers/missing/restart?t=10",
                     "/containers/maya/restart?t=10"]
    assert "card1 96C" in logs[0] and "quartz, maya" in logs[0]


def test_background_guard_does_not_make_the_caller_wait():
    """A restart can take 30 s per container; the fan loop calls check() and
    must get straight back."""
    import threading
    import time
    guard.DOCKER_URL = "http://proxy:2375"
    gate, calls = threading.Event(), []

    def slow(method, path, timeout=30):
        calls.append((method, path))
        if method == "POST":
            gate.wait(5)
        return [{"Names": ["/quartz"]}] if method == "GET" else None

    g, logs = guard.Guard(docker=slow, background=True), []
    t0 = time.time()
    g.check(HOT, S, 1000.0, logs.append)
    assert time.time() - t0 < 1 and g.trips == 1 and "in progress" in g.last_result
    g.check(HOT, S, 2000.0, logs.append)          # still acting: no second pile of calls
    gate.set()
    for _ in range(100):
        if not g._acting:
            break
        time.sleep(0.02)
    assert ("POST", "/containers/quartz/restart?t=10") in calls
    assert sum(1 for c in calls if c[0] == "POST") == 1
    assert "restart quartz" in g.last_result and logs
