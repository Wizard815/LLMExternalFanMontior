"""
GPU fans for the fan tiers (assist.py): a fan on each MI50, driven by an
ESP32 running the same firmware as the JBOD fans (esp32/jbod_fans, its
POST /set?pct=&ttl=&fs= API). With assist_enabled and gpu_fans_host set, the
fan curve drives these fans and iLO's chassis fans become the assist.

Fail-safe, twice over:
- every send carries ttl and fs: if the ESP32 stops hearing from fan-bridge
  for ttl seconds it runs the fans at gpu_fans_failsafe_pct (100) by itself
- the keep-alive stops when the control loop has said nothing for ttl seconds
  (stuck or crashed), so it cannot hold an old speed and temperature there
- while the ESP32 can't be reached the loop drops the tiers and drives iLO
  from the curve again, as if assist were off

Each fan can follow its own card: gpu_fans_cards maps cards (PCI address) to
the ESP32's fan channels, e.g. "0000:88:00.0=1, 0000:b1:00.0=2". A mapped
fan runs that card's curve; unmapped channels (and every channel when the map
is empty) run the hottest card's speed. gpu_fans_fitted lists the channels
with a fan wired ("1" while there is only one): empty channels are sent 0 so
the ESP32 doesn't call them stalled, and a card whose channel is empty counts
as having no fan, so iLO's chassis fans follow that card's curve. The ESP32 has a PWM and a tach pin per
fan; firmware 1.3.0+ takes one speed per fan (pcts=), older firmware gets
the highest of them for all fans (pct=), which is never too little.

GPU_FANS_TOKEN (falls back to JBOD_TOKEN) goes in the X-Token header.

USB instead of Wi-Fi (firmware 1.4.0+): set gpu_fans_host to the ESP32's
serial port, e.g. /dev/gpu-fans (pass /dev/serial/by-id/usb-... into the
container under that name). fan-bridge then writes "SET pct=.. pcts=.. ttl=..
fs=.. t=.." lines at 115200 baud and reads one JSON line back. No token over
USB. The port stays open: opening it resets most DevKits (100 % for ~2 s).
"""

import http.client
import json
import os
import stat
import select
import queue
import threading
import termios
import time
import urllib.error
import urllib.parse
import urllib.request

import config

TOKEN = os.environ.get("GPU_FANS_TOKEN") or os.environ.get("JBOD_TOKEN", "")
FAILS_TO_DROP = 3            # sends in a row that fail before the tiers are dropped


FAN_COUNT = 3                # channels on the ESP32 (jbod_fans firmware)


def card_map(s: dict) -> dict:
    """gpu_fans_cards "0000:88:00.0=1, 0000:b1:00.0=2" -> {pci: channel index 0..2}.
    Bad entries are skipped."""
    out = {}
    for part in (s.get("gpu_fans_cards") or "").replace(";", ",").split(","):
        pci, _, ch = part.strip().partition("=")
        pci, ch = pci.strip().lower(), ch.strip()
        if pci and ch.isdigit() and 1 <= int(ch) <= FAN_COUNT:
            out[pci] = int(ch) - 1
    return out


def fitted(s: dict) -> set:
    """gpu_fans_fitted "1,2" -> {0, 1}: the channels that have a fan wired.
    Empty or unreadable = all three."""
    out = {int(p) - 1 for p in (s.get("gpu_fans_fitted") or "").replace(";", ",").split(",")
           if p.strip().isdigit() and 1 <= int(p) <= FAN_COUNT}
    return out or set(range(FAN_COUNT))


def fitted_map(s: dict) -> dict:
    """card_map with only the cards whose channel has a fan. A card mapped to an
    empty channel has no fan of its own, so iLO cools it (loop.PerCardFans.unfanned)."""
    ch = fitted(s)
    return {pci: c for pci, c in card_map(s).items() if c in ch}


def manual_pct(s: dict, temp, auto: int):
    """The speed the dashboard's manual mode asks for, or None in auto. Once a
    card reaches the fan 2 temperature (or can't be read) manual gives way:
    the higher of manual and the curve runs."""
    if s.get("gpu_fans_mode") != "manual":
        return None
    want = int(s["gpu_fans_manual_pct"])
    if temp is None or temp >= s["gpu_fan2_on_c"]:
        return max(want, int(auto))
    return want


def floor_pct(s: dict) -> int:
    """The lowest speed a fitted fan is sent: the minimum setting, or the
    manual speed when that is lower."""
    lo = int(s["gpu_fans_min_pct"])
    return min(lo, int(s["gpu_fans_manual_pct"])) if s.get("gpu_fans_mode") == "manual" else lo


def config_args(s: dict) -> str:
    """The controller settings mi50_duo takes in each SET; other firmware ignores them."""
    return (f"min={floor_pct(s)} f2={s['gpu_fan2_mode']} f2on={s['gpu_fan2_on_c']:.0f} "
            f"f2max={s['gpu_fan2_max_c']:.0f} f2off={s['gpu_fan2_off_c']:.0f} "
            f"f2sec={s['gpu_fan2_off_sec']:.0f} hot={s['gpu_fans_hot_c']:.0f}")


def fix_order(d: dict) -> None:
    """Fan 2 temperatures in order: off < flat out <= on < everything full."""
    d["gpu_fan2_max_c"] = min(d["gpu_fan2_max_c"], d["gpu_fan2_on_c"])
    d["gpu_fan2_off_c"] = min(d["gpu_fan2_off_c"], d["gpu_fan2_max_c"] - 1)
    d["gpu_fans_hot_c"] = max(d["gpu_fans_hot_c"], d["gpu_fan2_on_c"] + 1)


def wire_pcts(pcts: list, s: dict) -> list:
    """What goes to the ESP32: fitted channels never below gpu_fans_min_pct,
    empty channels 0. The firmware runs 0 at its 20 % minimum and only calls a
    fan stalled when asked for 25 % or more, so an empty header never reads as a
    stall (which would put the real fans at 100 %)."""
    ch = fitted(s)
    return [max(int(p), floor_pct(s)) if i in ch else 0 for i, p in enumerate(pcts)]


def is_serial(host: str) -> bool:
    return host.startswith(("/dev/", "/hostdev/", "serial:"))   # /hostdev: the host's /dev in the container


SERIAL_DIRS = ("/dev/", "/hostdev/")


class SerialLink:
    """The ESP32 on a USB serial port: raw 115200 8N1, kept open."""

    BOOT_SEC = 2.5                 # opening the port resets the board; wait out its boot

    def __init__(self, path: str, opener=None):
        self.path = path[len("serial:"):] if path.startswith("serial:") else path
        # a serial port only: this path is opened read-write and written to, and it comes from a setting
        real = os.path.normpath(self.path)
        try:
            is_char = stat.S_ISCHR(os.stat(real).st_mode)
        except OSError:
            is_char = True                                     # not there (yet): opening it fails by itself
        if not real.startswith(SERIAL_DIRS) or not is_char:
            raise ValueError(f"{self.path} is not a serial port (a character device under /dev or /hostdev)")
        self.path = real
        self.fd = None
        self.opener = opener or self._open
        self.buf = b""

    def _open(self, path: str) -> int:
        fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            a = termios.tcgetattr(fd)
            a[0] = 0                                           # iflag: raw
            a[1] = 0                                           # oflag
            a[2] = termios.CS8 | termios.CREAD | termios.CLOCAL  # 8N1, no HUPCL: closing won't reset it
            a[3] = 0                                           # lflag: no echo, no canonical
            a[4] = a[5] = termios.B115200
            a[6][termios.VMIN], a[6][termios.VTIME] = 0, 0
            termios.tcsetattr(fd, termios.TCSANOW, a)
        except termios.error:
            pass                                               # a pty in tests
        time.sleep(self.BOOT_SEC)
        try:
            termios.tcflush(fd, termios.TCIFLUSH)              # boot chatter
        except termios.error:
            pass
        return fd

    def close(self) -> None:
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
        self.fd, self.buf = None, b""

    def command(self, line: str, timeout: float = 2.0) -> dict:
        """Write one line, return the first JSON line that comes back. Lines not
        starting with '{' are the firmware's debug text and are skipped."""
        try:
            if self.fd is None:
                self.fd = self.opener(self.path)
                self.buf = b""
            data = (line + "\n").encode()
            if os.write(self.fd, data) != len(data):
                # The port's buffer is full (the board is not reading). Half a
                # line would run into the next one and be read as one command.
                raise OSError(f"{self.path} took only part of the command")
            end = time.time() + timeout
            while True:
                while b"\n" in self.buf:
                    raw, self.buf = self.buf.split(b"\n", 1)
                    txt = raw.decode(errors="replace").strip()
                    if txt.startswith("{"):
                        out = json.loads(txt)
                        if "error" in out and "fw" not in out:
                            raise ValueError(f"ESP32: {out['error']}")
                        return out
                left = end - time.time()
                if left <= 0:
                    raise OSError(f"no answer from {self.path}")
                r, _, _ = select.select([self.fd], [], [], left)
                if r:
                    chunk = os.read(self.fd, 4096)
                    if not chunk:
                        raise OSError(f"{self.path} closed")
                    self.buf += chunk
        except OSError:
            self.close()           # unplugged or reset: reopen next time
            raise


_links = {}


def close_links(keep: str = None) -> None:
    """Let go of every serial port but keep (the one in use). A port that was
    saved earlier and then changed or blanked would stay open for good, and
    the bench test (tools/gpufans_test.py) needs fan-bridge off the port."""
    for host in [h for h in _links if h != keep]:
        _links.pop(host).close()


def fans_arg(s: dict) -> str:
    """gpu_fans_fitted as the firmware's fans= key ("1" or "1,2"); 1.5.0+ stores it
    and stops driving or judging empty channels. Older firmware ignores it."""
    return ",".join(str(i + 1) for i in sorted(fitted(s)))


def serial_line(pct, ttl: int, failsafe: int, temp=None, fans=None, extra=None) -> str:
    pcts = list(pct) if isinstance(pct, (list, tuple)) else None
    parts = [f"pct={int(max(pcts) if pcts else pct)}"]
    if pcts:
        parts.append("pcts=" + ",".join(str(int(p)) for p in pcts))
    parts += [f"ttl={int(ttl)}", f"fs={int(failsafe)}"]
    if temp is not None:
        parts.append(f"t={temp:.1f}")
    if fans:
        parts.append(f"fans={fans}")
    if extra:
        parts.append(extra)
    return "SET " + " ".join(parts)


def send(host: str, pct, ttl: int, failsafe: int, temp=None, timeout: float = 2.0, fans=None, extra=None) -> dict:
    """pct: one speed for all fans, or a list (one per fan): then pct= is the
    highest (older firmware) and pcts= carries each fan's own. host is an
    address (HTTP) or a serial port (/dev/..., USB)."""
    close_links(host if is_serial(host) else None)
    if is_serial(host):
        link = _links.get(host)
        if link is None:
            link = _links[host] = SerialLink(host)
        return link.command(serial_line(pct, ttl, failsafe, temp, fans, extra), timeout)
    pcts = list(pct) if isinstance(pct, (list, tuple)) else None
    q = {"pct": int(max(pcts) if pcts else pct), "ttl": int(ttl), "fs": int(failsafe)}
    if pcts:
        q["pcts"] = ",".join(str(int(p)) for p in pcts)
    if temp is not None:
        q["t"] = f"{temp:.1f}"
    if fans:
        q["fans"] = fans
    req = urllib.request.Request(f"http://{host}/set?{urllib.parse.urlencode(q)}", data=b"", method="POST",
                                 headers={"X-Token": TOKEN})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


class GpuFans:
    """request(pct) from the loop; run() sends on its own thread, at once on a
    change and every ttl/3 as a keep-alive. Results (on a change) come back
    through `results`: {"pct", "pcts", "ok", "detect_ts", "t0", "t1"}. pct is
    the curve's floor for the hottest card, pcts what each fan was asked for."""

    def __init__(self, sender=send):
        self.sender = sender
        self.results = queue.Queue()
        self._want = None          # (pct, pcts, detect_ts, temp)
        self._temp = None          # newest card temperature
        self._sent_temp = None     # the one in the last SET
        self._fed = 0.0            # when the control loop last spoke (monotonic)
        self._cv = threading.Condition()
        self.fails = 0
        self.stalled = []          # fitted channels (1-based) the ESP32 calls stalled
        self.esp = None
        self.error = None
        self.ts = None
        self.sent = None           # last pct the ESP32 accepted

    def configured(self, s: dict) -> bool:
        return bool((s.get("gpu_fans_host") or "").strip())

    def link_ok(self) -> bool:
        """False drops the fan tiers (iLO follows the curve): the ESP32 is not
        answering, or a fitted fan reads as stalled."""
        return self.fails < FAILS_TO_DROP and not self.stalled

    def request(self, pct: int, detect_ts=None, temp=None, pcts=None) -> None:
        """pct: the hottest card's floor; pcts: one per fan channel (None = pct on all)."""
        pcts = [int(p) for p in pcts] if pcts else [int(pct)] * FAN_COUNT
        with self._cv:
            self._want = (int(pct), pcts, detect_ts, temp)
            self._temp = temp
            self._fed = time.monotonic()
            self._cv.notify()

    def heat(self, temp) -> None:
        """The card temperature now (None = unknown). The speed can sit still while
        the card heats, and the ESP32 may switch a fan on temperature alone."""
        with self._cv:
            self._temp = temp
            self._fed = time.monotonic()
            if temp is not None and self._sent_temp is not None and abs(temp - self._sent_temp) >= 2:
                self._cv.notify()

    def snapshot(self) -> dict:
        return {"esp": self.esp, "ok": self.link_ok() and self.error is None, "error": self.error,
                "ts": self.ts, "sent_pct": self.sent[0] if self.sent else None,
                "sent_pcts": self.sent[1] if self.sent else None}

    def run(self) -> None:
        last = None                # (pct, temp) last asked for
        while True:
            s = config.load()
            with self._cv:
                if self._want is None:
                    self._cv.wait(timeout=max(1.0, s["gpu_fans_ttl_sec"] / 3))
                want, self._want = self._want, None
            s = config.load()      # the port may have been saved while we waited
            if not self.configured(s):
                self.fails, self.error, self.stalled = 0, None, []
                close_links()
                continue
            if want is not None:
                last = want
            if last is None or time.monotonic() - self._fed > s["gpu_fans_ttl_sec"]:
                continue           # no loop behind it: stay quiet, the ESP32 fails safe
            pct, pcts, detect_ts, _ = last
            temp = self._sent_temp = self._temp
            t0 = time.time()
            host = s["gpu_fans_host"].strip()
            more = {"extra": config_args(s)} if is_serial(host) else {}
            try:
                self.esp = self.sender(host, wire_pcts(pcts, s),
                                       int(s["gpu_fans_ttl_sec"]), s["gpu_fans_failsafe_pct"], temp,
                                       fans=fans_arg(s), **more)
                if not isinstance(self.esp, dict):
                    raise ValueError(f"unexpected answer: {str(self.esp)[:80]}")
                ok, self.fails = True, 0
                flags = self.esp.get("stalled") or []
                self.stalled = [i + 1 for i in sorted(fitted(s)) if i < len(flags) and flags[i]]
                self.error = f"fan {', '.join(map(str, self.stalled))} stalled" if self.stalled else None
            except (OSError, urllib.error.URLError, http.client.HTTPException, ValueError) as e:
                # HTTPException: a cut-off or garbled HTTP answer. Left uncaught it
                # ended this thread, and the restart forgot the speed to keep alive.
                ok, self.error = False, (str(getattr(e, "reason", e)) or type(e).__name__)[:200]
                self.fails += 1
            t1 = time.time()
            self.ts = t1
            r = {"pct": pct, "pcts": pcts, "ok": ok, "detect_ts": detect_ts, "t0": t0, "t1": t1}
            if ok:
                changed = (pct, pcts) != self.sent
                self.sent = (pct, pcts)
                if changed or want is not None:
                    self.results.put(r)
            elif want is not None:
                self.results.put(r)
                time.sleep(1)


DEFAULTS = {
    "gpu_fans_host": "",            # ESP32 for the GPU fans: address, or USB port (/dev/gpu-fans); empty = no tiers
    "gpu_fans_cards": "",           # "0000:88:00.0=1, 0000:b1:00.0=2": each card's own fan channel
    "gpu_fans_fitted": "1,2,3",     # channels with a fan wired; "1" while only fan 1 is in
    "gpu_fans_min_pct": 25,         # never below this while fan-bridge runs them
    "gpu_fans_failsafe_pct": 100,   # the ESP32 runs this when it stops hearing from us
    "gpu_fans_ttl_sec": 15,
    "gpu_fans_mode": "auto",        # auto (the curve) or manual
    "gpu_fans_manual_pct": 50,
    # Used by the mi50_duo controller (two fans in one duct), USB only:
    "gpu_fan2_mode": "auto",        # auto, on or off
    "gpu_fan2_on_c": 82,            # backup fan on
    "gpu_fan2_max_c": 78,           # or here with fan 1 already flat out
    "gpu_fan2_off_c": 72,           # off again after gpu_fan2_off_sec under this
    "gpu_fan2_off_sec": 120,
    "gpu_fans_hot_c": 95,           # everything full
}

SCHEMA = {
    "gpu_fans_host": (str, None, 120),
    "gpu_fans_cards": (str, None, 200),
    "gpu_fans_fitted": (str, None, 20),
    "gpu_fans_min_pct": (int, 0, 100),
    "gpu_fans_failsafe_pct": (int, 30, 100),
    "gpu_fans_ttl_sec": (float, 5, 120),
    "gpu_fans_mode": (str, ("auto", "manual"), None),
    "gpu_fans_manual_pct": (int, 0, 100),
    "gpu_fan2_mode": (str, ("auto", "on", "off"), None),
    "gpu_fan2_on_c": (float, 50, 90),
    "gpu_fan2_max_c": (float, 45, 90),
    "gpu_fan2_off_c": (float, 40, 89),
    "gpu_fan2_off_sec": (float, 10, 900),
    "gpu_fans_hot_c": (float, 60, 100),
}
