# jbod-fans (ESP32 firmware)

Drives three 4-pin PWM 140 mm fans that cool a JBOD's drive bays. fan-bridge
sends it a speed every few seconds; the ESP32 reads the fans' tach and an
optional exhaust probe, and falls back to safe speeds on its own.

For one duct with a main PWM fan and a relay backup fan, use the separate
`mi50_duo` sketch: [docs/gpu-fans/TWO-FAN-RELAY.md](../docs/gpu-fans/TWO-FAN-RELAY.md).

## GPU fans (one fan per MI50, firmware 1.3.0+)

First time, or fewer fans than cards: follow [docs/gpu-fans/ONE-FAN.md](../docs/gpu-fans/ONE-FAN.md)
(wiring, `tools/gpufans_test.py` bench test, `gpu_fans_fitted`).

The same board and firmware can drive a fan per GPU for fan-bridge's fan
tiers: wire each GPU's ducted fan to its own PWM/tach pair (fan 1 = GPIO25 +
GPIO32, fan 2 = GPIO26 + GPIO33, fan 3 = GPIO27 + GPIO35), give it its own name
on the setup page (e.g. `gpu-fans`), and set `gpu_fans_host` and
`gpu_fans_cards` (`0000:88:00.0=1, 0000:b1:00.0=2`) on the dashboard.
fan-bridge then sends `POST /set?pct=<highest>&pcts=<fan1>,<fan2>,<fan3>&ttl=15&fs=100`:
each fan follows its own card's curve. The failure rules below still apply to
every fan: no command for `ttl` s puts them all at the failsafe speed (100 %
for GPU fans), and a stalled fan puts the others at 100 %. Firmware 1.2.0
ignores `pcts` and runs every fan at `pct`.

### Over USB (firmware 1.4.0+, servers with no Wi-Fi)

Skip the Wi-Fi setup. Plug the ESP32's USB port into the server and set
`gpu_fans_host` to `/hostdev/serial/by-id/usb-...` (see the main README).
Commands are lines at 115200 baud: `SET pct=45 pcts=40,70,- ttl=15 fs=100`,
`STATUS`, `SELFTEST`, and on 1.5.0 `FANS 1,2` (which channels have a fan; also
`fans=` on `SET` and `/set`, stored in flash). Empty channels get no PWM and are
never called stalled. Each answer is one JSON line starting with `{`; anything
else is debug text. The first `SET` over USB closes the setup AP and turns
the radio off until the next reboot (unless Wi-Fi is set up too).

Wiring inside the server:

```
 12 V (server PDB/PSU, through a 2-3 A fuse) ── fan pin 2 (+12 V), every fan
 GND (same supply) ─────────────────────────── fan pin 1 and ESP32 GND
 server USB ── ESP32 USB port (5 V power + data; no buck converter)
 ESP32 GPIO25/26/27 ── fan 1/2/3 pin 4 (PWM)
 ESP32 GPIO32/33/35 ── fan 1/2/3 pin 3 (tach, 10k pull-up to 3.3 V)
```

What goes wrong:
- Don't also feed the ESP32 from a buck on 5V/VIN while it's on USB: two
  5 V sources fight. USB alone powers it.
- The fan 12 V GND and the ESP32 GND must be joined, or PWM and tach read garbage.
- Unplugged or hung ESP32: fan-bridge drops the tiers after 3 missed sends and
  iLO's fans follow the curve. The ESP32 on its own runs the failsafe speed
  (100 %) once it hasn't heard a command for `ttl` seconds.

## What happens when something breaks

These fans are the drives' only cooling, so every failure turns them **up**:

| Situation | Fans |
|---|---|
| Power on | 100 % for 2 s, then failsafe until the server checks in |
| Server sending normally | server's value, never below 20 % |
| Exhaust probe hotter than the server's value asks for | probe curve wins |
| No command for `ttl` s (server, container or Wi-Fi down) | probe curve (≥ 40 %) if fitted, else failsafe (default 80 %, set from the dashboard) |
| A fan stalls (asked ≥ 25 %, reads < 150 rpm for 5 s) | the other fans go to 100 % |

On-board LED: solid = server in charge, slow blink = failsafe/probe, fast blink = stalled fan.

## Wiring

```
 12 V 2 A brick ── DC jack ──┬──────────────── fan 1/2/3 pin 2 (+12 V)
                             └── buck 12→5 V ── ESP32 5V/VIN
 GND (common) ──────────────────────────────── fan pin 1, buck GND, ESP32 GND

 ESP32 GPIO25 ─────────────────── fan 1 pin 4 (PWM)
 ESP32 GPIO26 ─────────────────── fan 2 pin 4
 ESP32 GPIO27 ─────────────────── fan 3 pin 4

 3.3 V ─[10k]─┬─ ESP32 GPIO32 ─── fan 1 pin 3 (tach)
 3.3 V ─[10k]─┼─ ESP32 GPIO33 ─── fan 2 pin 3
 3.3 V ─[10k]─┴─ ESP32 GPIO35 ─── fan 3 pin 3

 DS18B20 (optional, taped in the JBOD's rear exhaust):
   red 3.3 V, black GND, yellow ─ GPIO4, with 4.7k from GPIO4 to 3.3 V
```

4-pin fan header, looking at the pins: 1 GND (black), 2 +12 V (yellow/red),
3 tach (green), 4 PWM (blue), with pin 1 at the end next to the key.

- **Pull tach lines up to 3.3 V only.** Pulling them up to 5 V or 12 V can kill the ESP32.
- **PWM straight from the GPIO** works for Noctua, Arctic and most current
  fans (they accept 3.3 V logic). If a fan ignores it, drive PWM through a
  2N7000 or an NPN as an open-drain stage, and set `PWM_INVERTED 1`.
- Power: three 140 mm fans draw 0.3–1 A at 12 V combined, depending on model. A 12 V 2 A brick
  is plenty. Keep mains out of the printed tray: use an external brick.

Everything fits on a 7 × 9 cm perfboard, which screws onto the shelf in
`hardware/jbod-hanger`.

## Flashing

**Prebuilt (no toolchain):** flash `firmware/jbod-fans-1.5.0-esp32.bin` at address
**0x0**, from https://espressif.github.io/esptool-js/ in Chrome/Edge or with
`esptool --chip esp32 write-flash 0x0 firmware/jbod-fans-1.5.0-esp32.bin`.
The full steps are in the [build guide](../docs/jbod/GUIDE.md#5-flash-the-esp32).

**First boot:** join the Wi-Fi network `jbod-fans-setup` (password `jbodfans`)
and fill in the page that opens (or go to `http://192.168.4.1/setup`): your
Wi-Fi, the API token (same as `JBOD_TOKEN`), a name and an update password.
Hold BOOT for 5 s to get back to setup later.

**Updates:** open `http://<ip>/update?token=<token>` and upload `jbod-fans-X.Y.Z-ota.bin`.

### Building from source

Rebuild the prebuilt images with `./build_release.sh`. It refuses to run while
a `secrets.h` exists, so your Wi-Fi details never end up in a shared file.

1. Optional: `cp jbod_fans/secrets.example.h jbod_fans/secrets.h` to pre-fill
   the setup page's defaults (handy for your own builds; never for a release).
2. Pick a build route:
   - **PlatformIO** (it fetches the libraries itself). Run these from `esp32/`:
     ```bash
     pio run -t upload
     ```
     ```bash
     pio device monitor
     ```
   - **Arduino IDE:** install the "esp32 by Espressif" board package and the
     **OneWire** and **DallasTemperature** libraries, open
     `jbod_fans/jbod_fans.ino`, board "ESP32 Dev Module", then upload.
     If you skip the probe, set `USE_EXHAUST_PROBE 0` and leave the libraries out.
3. Later updates over Wi-Fi: use the `/update` page, or
   ```bash
   pio run -e ota -t upload --upload-flags=--auth=YOUR_OTA_PASSWORD
   ```

Check it works (open `http://jbod-fans.local/` for the status page):

```bash
curl http://jbod-fans.local/status
```

```bash
curl -X POST -H "X-Token: change-me" "http://jbod-fans.local/set?pct=50&ttl=30"
```

Then run the self-test (or use **Self-test fans** on the dashboard) and read
`selftest` in the status after ~36 s. Every fan should say `ok`:

```bash
curl -X POST -H "X-Token: change-me" http://jbod-fans.local/selftest
```

The firmware builds with Arduino-ESP32 core 3.x (tested 3.3) and should also build on 2.x.

## API

| | |
|---|---|
| `GET /status` | `{mode, pct, cmd_pct, cmd_age_s, ttl_s, failsafe_pct, rpm[3], stalled[3], probe_c, server_temp_c, uptime_s, rssi, fw}` |
| `GET/POST /setup` | Wi-Fi, token, name, update password. Open on the setup network; needs `?token=` on your LAN. |
| `GET/POST /update` | Browser firmware upload (`-ota.bin`). Same access rule as `/setup`. |
| `POST /selftest` | header `X-Token`. ~36 s wiring check: all fans at 30/60/100 %, then each alone at 100 %. Results (rpm + a verdict per fan: ok, no tach, PWM ignored, PWM inverted, crossed wires) appear under `selftest` in `/status`. Also a button on the dashboard. |
| `POST /set?pct=N&ttl=S&fs=F&t=T` | header `X-Token`. pct 0–100, ttl 5–600 s, fs = failsafe 30–100 % (stored in flash), t = hottest drive (display only). Returns the status. |

Tune pins, the probe curve and the safety limits at the top of `jbod_fans.ino`.
