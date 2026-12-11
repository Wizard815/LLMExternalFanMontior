"""
Fan control for an ATX motherboard through Linux hwmon PWM channels.

The loop asks for a fan *floor* in percent.
  - floor 0            -> hand the channels back to the board's own curve
                          (pwmN_enable = 2, BIOS/EC automatic)
  - floor 1..100       -> take the channels (pwmN_enable = 1) and run them at
                          that duty, but never below what the board was
                          running them at when we took over.
The loop only raises the floor above what the board does on its own (baseline
learning), so handing back never makes the fans slower than the board wants.

Tested with the nct6687 driver (MSI boards, NCT6687D:
https://github.com/Fred78290/nct6687d). Any hwmon driver with pwmN /
pwmN_enable files works; set ATX_AUTO_ENABLE if its automatic mode is not 2.

Environment:
  ATX_HWMON          hwmon `name` to look for (default nct6687)
  ATX_HWMON_ROOTS    where to look, comma-separated (default /fanchip,/sys/class/hwmon).
                     In a container, bind the chip's platform dir writable at /fanchip,
                     e.g. /sys/devices/platform/nct6687.2592 -> /fanchip.
  ATX_FANS           PWM channel numbers to drive, e.g. "4,6" (required)
  ATX_AMBIENT_LABEL  temp label used as "ambient" (default System)
  ATX_AUTO_ENABLE    value of pwmN_enable for the board's own curve (default 2)
  ATX_OWNED_FANS     PWM channels taken from the board for good, e.g. "2" (a GPU
                     blower on a header the BIOS can't regulate from GPU temps).
                     Always manual: duty = max(floor, ATX_OWNED_MIN_PCT), never
                     handed back, and set to 100% when fan-monitor exits.
                     They don't count toward the learned board baseline.
  ATX_OWNED_MIN_PCT  idle duty of owned channels (default 30)
"""

import glob
import os
import threading

LOG_PREFIX = "[fan-monitor]"
MANUAL = "1"


def log(msg: str) -> None:
    print(f"{LOG_PREFIX} {msg}", flush=True)


def _read(path: str):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


def _write(path: str, value) -> None:
    with open(path, "w") as f:
        f.write(str(value))


def find_hwmon(name: str, roots) -> str:
    """The hwmon directory whose `name` file matches. A root may be a hwmon
    class dir (/sys/class/hwmon) or a platform device dir (whose hwmon/hwmonN
    subdir holds the files)."""
    for root in roots:
        for d in sorted(glob.glob(os.path.join(root, "hwmon*")) + glob.glob(os.path.join(root, "hwmon", "hwmon*"))):
            if _read(os.path.join(d, "name")) == name:
                return d
    raise FileNotFoundError(f"no hwmon named {name!r} under {', '.join(roots)}")


def parse_channels(value: str, required: bool = True) -> list:
    chans = []
    for part in (value or "").replace(" ", "").split(","):
        if part:
            n = int(part)
            if n < 1:
                raise ValueError(f"bad ATX_FANS channel {part!r}")
            chans.append(n)
    if not chans and required:
        raise ValueError("ATX_FANS is not set (e.g. ATX_FANS=4,6)")
    return chans


def pct_to_pwm(pct: int) -> int:
    pct = max(0, min(100, int(pct)))
    return round(pct * 255 / 100)


def pwm_to_pct(pwm) -> int:
    try:
        return round(int(pwm) * 100 / 255)
    except (TypeError, ValueError):
        return None


class AtxFanController:
    """Drives the listed hwmon PWM channels.
    set_fan_floor_pct(pct) -> bool, read_status() -> dict, release()."""

    def __init__(self, hwmon_dir: str = None, channels=None, ambient_label: str = None,
                 auto_enable: str = None, owned=None, owned_min_pct: int = None):
        name = os.environ.get("ATX_HWMON", "nct6687")
        roots = [r for r in os.environ.get("ATX_HWMON_ROOTS", "/fanchip,/sys/class/hwmon").split(",") if r]
        self.dir = hwmon_dir or find_hwmon(name, roots)
        self.owned = list(owned if owned is not None
                          else parse_channels(os.environ.get("ATX_OWNED_FANS", ""), required=False))
        self.channels = channels if channels is not None else parse_channels(
            os.environ.get("ATX_FANS", ""), required=not self.owned)
        self.channels = [c for c in self.channels if c not in self.owned]
        self.owned_min_pct = max(0, min(100, int(owned_min_pct if owned_min_pct is not None
                                                 else os.environ.get("ATX_OWNED_MIN_PCT", "30"))))
        self.ambient_label = ambient_label or os.environ.get("ATX_AMBIENT_LABEL", "System")
        self.auto_enable = str(auto_enable or os.environ.get("ATX_AUTO_ENABLE", "2"))
        self._lock = threading.Lock()
        for ch in self.channels + self.owned:
            for f in (f"pwm{ch}", f"pwm{ch}_enable"):
                p = os.path.join(self.dir, f)
                if not os.path.exists(p):
                    raise FileNotFoundError(f"{p} missing (does the driver support PWM control?)")
                if not os.access(p, os.W_OK):
                    raise PermissionError(f"{p} is not writable (mount the chip's sysfs dir read-write)")
        self._board_pwm = {}  # duty the board ran each channel at when we took it
        log(f"ATX fan control: {self.dir}, shared channels {self.channels}, "
            f"owned channels {self.owned} (idle {self.owned_min_pct}%)")
        # Take the owned channels now so the BIOS never runs them again.
        self._set_owned(0)

    def _set_owned(self, pct: int) -> None:
        duty = pct_to_pwm(max(int(pct), self.owned_min_pct))
        for ch in self.owned:
            if not self._manual(ch):
                _write(self._p(ch, "_enable"), MANUAL)
            _write(self._p(ch), duty)

    def _p(self, ch: int, suffix: str = "") -> str:
        return os.path.join(self.dir, f"pwm{ch}{suffix}")

    def _manual(self, ch: int) -> bool:
        return _read(self._p(ch, "_enable")) == MANUAL

    def set_fan_floor_pct(self, pct: int) -> bool:
        """One floor for every fan (assist off)."""
        return self.set_floors(pct, pct)

    def set_floors(self, gpu_pct: int, system_pct: int) -> bool:
        """Owned (GPU) fans at max(gpu_pct, ATX_OWNED_MIN_PCT); shared (system)
        fans raised to system_pct above the board, or handed back at 0."""
        pct = int(system_pct)
        try:
            with self._lock:
                self._set_owned(int(gpu_pct))
                for ch in self.channels:
                    if pct <= 0:
                        if self._manual(ch):
                            _write(self._p(ch, "_enable"), self.auto_enable)
                        self._board_pwm.pop(ch, None)
                        continue
                    if not self._manual(ch):
                        # remember what the board was doing, then take the channel
                        self._board_pwm[ch] = int(_read(self._p(ch)) or 0)
                        _write(self._p(ch, "_enable"), MANUAL)
                    _write(self._p(ch), max(pct_to_pwm(pct), self._board_pwm.get(ch, 0)))
            return True
        except OSError as e:
            log(f"ERROR setting fan floors {gpu_pct}% / {system_pct}%: {e}")
            return False

    def release(self) -> None:
        """Give the shared channels back to the board and leave the owned ones at
        100% (on shutdown: nothing regulates them once we're gone)."""
        self.set_fan_floor_pct(0)
        try:
            with self._lock:
                self._set_owned(100)
        except OSError as e:
            log(f"ERROR setting owned fans to 100% on exit: {e}")

    def read_status(self) -> dict:
        """{"fans": [{"name", "pct", "rpm", "health", "mode", "driven"}], "floor_pct", "ambient_c"}
        Lists every fan that spins or is driven; pct is the PWM duty."""
        fans, floor, owned_pct = [], 0, None
        for inp in sorted(glob.glob(os.path.join(self.dir, "fan*_input")),
                          key=lambda p: int(os.path.basename(p)[3:].split("_")[0])):
            ch = int(os.path.basename(inp)[3:].split("_")[0])
            rpm = _read(inp)
            rpm = int(rpm) if rpm and rpm.lstrip("-").isdigit() else None
            driven = ch in self.channels
            owned = ch in self.owned
            if not driven and not owned and not rpm:
                continue
            manual = self._manual(ch)
            pct = pwm_to_pct(_read(self._p(ch)))
            label = _read(os.path.join(self.dir, f"fan{ch}_label")) or f"Fan {ch}"
            fans.append({
                "name": f"{label}{' **' if owned else (' *' if driven else '')}",
                "pct": pct, "rpm": rpm,
                "health": "OK" if rpm else ("no tach" if owned else ("Stopped" if driven else None)),
                "mode": "fan-bridge" if manual else "board",
                # Owned fans are not "driven": they must not feed baseline learning
                # or the floor adopted at start-up.
                "driven": driven, "owned": owned,
            })
            if driven and manual and pct is not None:
                floor = max(floor, pct)
            if owned and pct is not None:
                owned_pct = pct if owned_pct is None else max(owned_pct, pct)
        ambient = None
        for lab in glob.glob(os.path.join(self.dir, "temp*_label")):
            if _read(lab) == self.ambient_label:
                v = _read(lab.replace("_label", "_input"))
                if v and v.lstrip("-").isdigit():
                    ambient = int(v) / 1000
                break
        return {"fans": fans, "floor_pct": floor, "owned_pct": owned_pct, "ambient_c": ambient}
