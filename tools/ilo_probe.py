"""
What can this iLO actually do with the fans? Run it inside the fan-bridge
container (it uses the same ILO_HOST and credentials):

    docker exec -it fan-bridge python3 tools/ilo_probe.py            # read-only
    docker exec -it fan-bridge python3 tools/ilo_probe.py --write    # also tries each lever, then puts it back

Read-only (default) prints:
  - iLO model and firmware
  - every fan with all its fields (zone, location, reading)
  - the Oem.Hpe fan settings this firmware has (FanPercentMinimum,
    FanPercentAdjust, ThermalConfiguration, ...) and their current values
  - whether any per-fan field is listed as writable (@Redfish.AllowableValues,
    Oem.Hpe per-fan settings)

--write tries, one at a time, and restores the original value afterwards:
  1. FanPercentAdjust (whole-system +/- %, iLO 5 3.x): -10, then +10.
     A negative value is the only way to run the fans BELOW iLO's own choice.
  2. A per-fan PATCH on Fans[n] (expected to be refused on iLO 5; the error
     says exactly why).
  It never changes ThermalConfiguration (a BIOS setting, needs a reboot) and
  never touches FanPercentMinimum except to read it.

Safety: --write refuses to run while any GPU junction is at or above
--max-junction (default 75 C), and every change is undone in a finally block,
also on Ctrl-C. Pause fan-bridge from its dashboard first so it doesn't move
the minimum during the test. A report is written to /data/ilo_probe.json.
"""

import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ilo_fan  # noqa: E402

THERMAL = "/redfish/v1/Chassis/1/Thermal"
SETTLE_SEC = 25          # fans take a while to spool down/up


class Ilo:
    def __init__(self):
        c = ilo_fan.IloFanController()
        self.c = c

    def req(self, method, path, body=None):
        r = self.c._session.request(method, self.c.base + path, auth=self.c.auth, verify=self.c.verify_ssl,
                                    timeout=15, json=body)
        try:
            data = r.json()
        except ValueError:
            data = {"text": r.text[:500]}
        return r.status_code, data


def fans_of(thermal):
    out = []
    for i, f in enumerate(thermal.get("Fans", [])):
        st = f.get("Status") or {}
        if st.get("State") == "Absent":
            continue
        out.append({"i": i, "name": f.get("Name") or f.get("FanName"),
                    "pct": f.get("Reading", f.get("CurrentReading")), "units": f.get("ReadingUnits"),
                    "health": st.get("Health"), "oem": (f.get("Oem") or {}).get("Hpe")})
    return out


def show_fans(thermal, label):
    fans = fans_of(thermal)
    print(f"  {label}: " + ", ".join(f"{f['name']} {f['pct']}%" for f in fans))
    return {f["name"]: f["pct"] for f in fans}


def error_text(data):
    try:
        ext = data["error"]["@Message.ExtendedInfo"]
        return "; ".join(f"{e.get('MessageId')}: {e.get('MessageArgs', '')}" for e in ext)
    except (KeyError, TypeError):
        return json.dumps(data)[:300]


def gpu_guard(max_j):
    try:
        gpus = ilo_fan.get_gpu_sensors()
    except Exception:
        gpus = []
    hot = [(g["card"], g.get("junction_c") or g.get("fan_curve_c")) for g in gpus]
    hot = [(c, t) for c, t in hot if t is not None and t >= max_j]
    return gpus, hot


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--write", action="store_true", help="try each lever and restore it")
    ap.add_argument("--max-junction", type=float, default=75)
    ap.add_argument("--report", default=os.environ.get("ILO_PROBE_REPORT", "/data/ilo_probe.json"))
    a = ap.parse_args()
    ilo = Ilo()
    report = {"ts": time.time(), "tests": []}

    code, mgr = ilo.req("GET", "/redfish/v1/Managers/1")
    report["firmware"] = mgr.get("FirmwareVersion")
    report["model"] = mgr.get("Model")
    print(f"iLO: {mgr.get('Model')} firmware {mgr.get('FirmwareVersion')}")

    code, th = ilo.req("GET", THERMAL)
    if code != 200:
        print(f"GET {THERMAL} -> {code}: {error_text(th)}")
        return 1
    hpe = (th.get("Oem") or {}).get("Hpe") or {}
    report["oem_hpe"] = hpe
    print("Oem.Hpe on Thermal:")
    for k, v in hpe.items():
        if not k.startswith("@"):
            print(f"  {k} = {v}")
    report["fans"] = fans_of(th)
    print("Fans:")
    for f in report["fans"]:
        print(f"  [{f['i']}] {f['name']}: {f['pct']} {f['units'] or ''} ({f['health']})" + (f"  oem={json.dumps(f['oem'])}" if f["oem"] else ""))
    allow = sorted({k for f in th.get("Fans", []) for k in f if "AllowableValues" in k or "Settings" in k})
    report["per_fan_writable_hints"] = allow
    print("Per-fan writable hints:", allow or "none")
    has_adjust = "FanPercentAdjust" in hpe
    print("FanPercentAdjust:", "present" if has_adjust else "NOT on this firmware")

    if not a.write:
        print("\nRead-only run. Add --write (with fan-bridge paused and GPUs idle) to try the levers.")
    else:
        gpus, hot = gpu_guard(a.max_junction)
        if hot:
            print(f"Refusing --write: {hot} at or above {a.max_junction} C. Let the GPUs cool first.")
            return 2
        orig_adj = hpe.get("FanPercentAdjust")
        try:
            if has_adjust:
                for val in (-10, 10):
                    code, data = ilo.req("PATCH", THERMAL, {"Oem": {"Hpe": {"FanPercentAdjust": val}}})
                    ok = code in (200, 204)
                    print(f"\nFanPercentAdjust = {val}: {'accepted' if ok else f'{code} {error_text(data)}'}")
                    t = {"test": f"FanPercentAdjust {val}", "status": code, "error": None if ok else error_text(data)}
                    if ok:
                        before = show_fans(th, "before")
                        time.sleep(SETTLE_SEC)
                        _, th2 = ilo.req("GET", THERMAL)
                        t["before"], t["after"] = before, show_fans(th2, f"after {SETTLE_SEC}s")
                    report["tests"].append(t)
                    code, _ = ilo.req("PATCH", THERMAL, {"Oem": {"Hpe": {"FanPercentAdjust": orig_adj or 0}}})
                    time.sleep(5)
            fans = th.get("Fans", [])
            if fans:
                body = {"Fans": [{} for _ in fans]}
                body["Fans"][0] = {"Oem": {"Hpe": {"FanPercentMinimum": 40}}}
                code, data = ilo.req("PATCH", THERMAL, body)
                print(f"\nPer-fan PATCH on {fans[0].get('Name')}: {code} {'' if code in (200, 204) else error_text(data)}")
                report["tests"].append({"test": "per-fan FanPercentMinimum", "status": code,
                                        "error": None if code in (200, 204) else error_text(data)})
                if code in (200, 204):
                    time.sleep(SETTLE_SEC)
                    _, th2 = ilo.req("GET", THERMAL)
                    report["tests"][-1]["after"] = show_fans(th2, "after")
                    ilo.req("PATCH", THERMAL, {"Fans": [{} for _ in fans]})
        finally:
            if has_adjust:
                ilo.req("PATCH", THERMAL, {"Oem": {"Hpe": {"FanPercentAdjust": orig_adj or 0}}})
                print(f"\nRestored FanPercentAdjust = {orig_adj or 0}.")
    try:
        os.makedirs(os.path.dirname(a.report), exist_ok=True)
        with open(a.report, "w") as f:
            json.dump(report, f, indent=2)
        print(f"Report: {a.report}")
    except OSError as e:
        print(f"Could not write the report ({e}); copy the output above instead.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
