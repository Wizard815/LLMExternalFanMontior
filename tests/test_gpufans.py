"""gpufans.py: GPU fans on an ESP32 for the fan tiers (fake sender, no network)."""
import os
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("SETTINGS_PATH", os.path.join(tempfile.mkdtemp(), "settings.json"))

import config   # noqa: E402
import gpufans  # noqa: E402


def test_sends_min_ttl_and_failsafe_then_drops_the_link_after_three_failures():
    config.save({"gpu_fans_host": "esp-gpu.local", "gpu_fans_min_pct": 25, "gpu_fans_failsafe_pct": 100,
                 "gpu_fans_ttl_sec": 5})
    calls, down = [], {"v": False}

    def sender(host, pct, ttl, fs, temp=None):
        if down["v"]:
            raise OSError("no route")
        calls.append((host, pct, ttl, fs))
        return {"pct": pct}

    g = gpufans.GpuFans(sender)
    threading.Thread(target=g.run, daemon=True).start()
    g.request(10, None, 70.0)
    r = g.results.get(timeout=3)
    assert r["ok"] and r["pct"] == 10
    assert calls[-1] == ("esp-gpu.local", 25, 5, 100)       # never below the minimum
    assert g.link_ok() and g.snapshot()["sent_pct"] == 10
    down["v"] = True
    for _ in range(3):
        g.request(80)
        time.sleep(1.2)
    assert not g.link_ok() and "no route" in g.snapshot()["error"]
    while not g.results.empty():
        assert not g.results.get_nowait()["ok"]                 # each failed change is reported
    down["v"] = False
    g.request(80)
    assert g.results.get(timeout=3)["ok"] and g.link_ok()


def test_not_configured_means_no_tiers():
    assert not gpufans.GpuFans().configured({"gpu_fans_host": " "})
    assert gpufans.GpuFans().configured({"gpu_fans_host": "10.0.0.9"})
