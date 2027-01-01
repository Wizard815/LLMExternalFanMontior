"""
Bench test for the GPU fans ESP32 over USB (firmware 1.4.0+; 1.5.0 also stores
which fans are wired). Checks the
wiring of the fans you have, before fan-bridge takes the port.

    python3 tools/gpufans_test.py /dev/serial/by-id/usb-...            # fan 1 only
    python3 tools/gpufans_test.py /dev/serial/by-id/usb-... --fans 1,2 # once fan 2 is in

Inside the container (blank gpu_fans_host on the dashboard first, so
fan-bridge lets go of the port):

    docker exec -it fan-bridge python3 tools/gpufans_test.py /hostdev/serial/by-id/usb-... --fans 1

Steps (about 90 s):
  1. STATUS: firmware version and link.
  2. SELFTEST (~36 s): the firmware's own verdict per fan. Empty channels
     say "no tach signal"; that's expected and skipped.
  3. Sweep: each wired fan at 30, 50, 75, 100 %, empty channels at 0. The
     rpm must climb with the %. Also checks no empty channel reads as stalled.
  4. Failsafe: stop talking for ttl (5 s). The ESP32 must go to the failsafe
     speed (100 %) on its own.
Exit code 0 when every check passes. Only the standard library (Linux, macOS).
"""

import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("SETTINGS_PATH", "/tmp/gpufans_test_settings.json")

import config   # noqa: E402,F401  (before gpufans: config imports it)
import gpufans  # noqa: E402

SWEEP = (30, 50, 75, 100)


def fitted(arg: str) -> list:
    return sorted(gpufans.fitted({"gpu_fans_fitted": arg}))


def main(argv=None, link=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("port", help="serial port, e.g. /dev/serial/by-id/usb-...")
    ap.add_argument("--fans", default="1", help="wired channels, e.g. 1 or 1,2 (default 1)")
    ap.add_argument("--settle", type=float, default=6.0, help="seconds per sweep step (default 6)")
    a = ap.parse_args(argv)
    chans = fitted(a.fans)
    wired = ",".join(str(i + 1) for i in chans)
    link = link or gpufans.SerialLink(a.port)
    fails = []

    def check(ok: bool, what: str):
        print(("  ok    " if ok else "  FAIL  ") + what)
        if not ok:
            fails.append(what)

    def setp(pct: int, ttl=15):
        pcts = [pct if i in chans else 0 for i in range(gpufans.FAN_COUNT)]
        return link.command(gpufans.serial_line(pcts, ttl, 100, fans=wired))

    print(f"Opening {a.port} (the board resets: fans 100 % for ~2 s)...")
    st = link.command("STATUS")
    print(f"1. Firmware {st.get('fw')}, link {st.get('link')}, mode {st.get('mode')}")
    try:
        fw = tuple(int(x) for x in str(st.get("fw", "0")).split(".")[:2])
    except ValueError:
        # mi50-duo (two fans in one duct) answers "mi50-duo-2.0": it has no
        # self-test and one PWM fan, so these steps do not fit it.
        print(f"   This test is for the jbod-fans firmware (1.4.0+), not {st.get('fw')!r}.\n"
              "   For mi50-duo follow docs/gpu-fans/TWO-FAN-RELAY.md.")
        link.close()
        return 2
    check(fw >= (1, 4), "firmware 1.4.0 or newer")
    if fw >= (1, 5):                                   # 1.5.0 stores which channels have a fan
        st = link.command(f"FANS {wired}")
        print(f"   fans wired: {[i + 1 for i, w in enumerate(st.get('wired') or []) if w]}")
        check([bool(w) for w in st.get("wired") or []] == [i in chans for i in range(gpufans.FAN_COUNT)],
              f"ESP32 stored fans wired = {wired}")
    else:
        print("   (1.4.0: empty channels get 20 % PWM; 1.5.0 turns them off)")

    print("2. Self-test (~36 s)...")
    link.command("SELFTEST")
    end = time.time() + 60
    while time.time() < end:
        time.sleep(3)
        st = link.command("STATUS")
        t = st.get("selftest") or {}
        if t.get("state") == "done":
            break
        print(f"   step {t.get('step')}/{t.get('of')}")
    fans = (st.get("selftest") or {}).get("fans") or []
    check(len(fans) == gpufans.FAN_COUNT, "self-test finished")
    for i in chans:
        if i < len(fans):
            f = fans[i]
            print(f"   fan {i + 1}: 30 % {f['rpm30']} rpm, 60 % {f['rpm60']}, 100 % {f['rpm100']}, alone {f['alone']}")
            check(f["verdict"].startswith("ok"), f"fan {i + 1}: {f['verdict']}")

    print("3. Sweep...")
    last = {i: 0 for i in chans}
    for pct in SWEEP:
        setp(pct)
        time.sleep(a.settle)
        st = setp(pct)
        rpm = st.get("rpm") or [0] * gpufans.FAN_COUNT
        print(f"   {pct:3d} %: " + ", ".join(f"fan {i + 1} {rpm[i]} rpm" for i in chans) + f"  (mode {st.get('mode')})")
        for i in chans:
            check(rpm[i] > last[i], f"fan {i + 1} faster at {pct} % than the step before")
            last[i] = rpm[i]
        empty_stalled = [i + 1 for i in range(gpufans.FAN_COUNT) if i not in chans and (st.get("stalled") or [])[i]]
        check(not empty_stalled, f"no empty channel reads as stalled at {pct} %" +
              (f" (channels {empty_stalled})" if empty_stalled else ""))

    print("4. Failsafe: going quiet for ttl (5 s)...")
    setp(30, ttl=5)
    time.sleep(8)
    st = link.command("STATUS")
    pcts = st.get("pcts") or []
    print(f"   mode {st.get('mode')}, pcts {pcts}")
    # After a while the empty channels (now at 100 %, 0 rpm) read as stalled; that mode is fine too.
    check(str(st.get("mode")).startswith(("failsafe", "stall")) and all(pcts[i] == st.get("failsafe_pct") for i in chans),
          f"ESP32 ran the failsafe speed ({st.get('failsafe_pct')} %) on its own")
    link.close()

    print("\nAll checks passed." if not fails else f"\n{len(fails)} check(s) failed:\n  " + "\n  ".join(fails))
    print("The fans stay at the failsafe speed until fan-bridge sends again.")
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
