#!/usr/bin/env python3
"""Set fan-bridge up for the two-fan ESP32 controller (esp32/mi50_duo) with
iLO's chassis fans as the assist, in one go. Run inside the container:

  docker compose exec fan-bridge python3 /app/tools/setup_duo.py

Everything it writes can be changed on the dashboard afterwards. It leaves the
Argos address, the cards and the other settings alone."""

import argparse
import glob
import json
import os
import sys
import urllib.error
import urllib.request

SETTINGS = {
    "assist_enabled": True,
    "assist_mode": "assist",
    "assist_start_c": 84,
    "assist_full_c": 90,
    "assist_release_c": 78,
    "assist_gpu_fan_pct": 95,
    "gpu_fans_mode": "auto",
    "gpu_fans_cards": "",            # one duct: the hottest card drives it
    "gpu_fans_fitted": "1",
    "gpu_fan2_mode": "auto",
    "busy_floor_pct": 80,
    "thresholds": [[50, 30], [60, 45], [68, 70], [74, 85], [80, 100], [95, 100]],
}


def find_port(patterns=("/hostdev/serial/by-id/*", "/dev/serial/by-id/*")) -> str:
    """The one USB serial port; several (or none) need --port."""
    for pattern in patterns:
        found = sorted(glob.glob(pattern))
        if len(found) == 1:
            return found[0]
        if found:
            raise SystemExit("More than one USB serial port; pick the ESP32 with --port:\n  " + "\n  ".join(found))
    raise SystemExit("No USB serial port found. Plug the ESP32 into the server, or give --port.")


def main(argv=None) -> None:
    a = argparse.ArgumentParser(description=__doc__)
    a.add_argument("--port", help="the ESP32's serial port as the container sees it")
    a.add_argument("--url", default="http://127.0.0.1:5000")
    args = a.parse_args(argv)
    body = {**SETTINGS, "gpu_fans_host": args.port or find_port()}
    headers = {"Content-Type": "application/json"}
    token = os.environ.get("FAN_BRIDGE_TOKEN", "").strip()
    if token:
        headers["X-Fan-Token"] = token
    req = urllib.request.Request(args.url + "/api/settings", data=json.dumps(body).encode(), headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            saved = json.load(r)["settings"]
    except urllib.error.URLError as e:
        sys.exit(f"Could not save the settings: {e}")
    for key in body:
        print(f"{key} = {saved.get(key)}")


if __name__ == "__main__":
    main()
