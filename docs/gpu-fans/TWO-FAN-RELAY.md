# GPU fans: one duct, a main fan and a relay backup

One duct cools both MI50s. An ESP32 on the server's USB runs two fans, and
fan-bridge tells it how fast to go.

| Tier | What | When |
|---|---|---|
| 1 | Fan 1, 4-wire PWM | Always. Follows the fan curve on the hottest card |
| 2 | Fan 2, 2-wire on a relay | 82 °C, or 78 °C with fan 1 at 95 %+, or fan 1 stalled. Off after 2 min under 72 °C |
| 3 | iLO chassis fan minimum | From 84 °C with fan 1 flat out; any card at 90 °C |

The temperatures are fan-bridge's control temperature: the hotter of junction
and HBM + 11 °C.

## Wiring

| From | To |
|---|---|
| ESP32 D18 | 1k resistor, then fan 1 PWM wire |
| ESP32 D19 | Fan 1 tach wire, with 10k from D19 to 3V3 |
| ESP32 D32 | Relay S |
| ESP32 VIN, GND | Relay +, - |
| 12 V + (fused) | Fan 1 +12 V, relay COM |
| Relay NC | Fan 2 red |
| 12 V - | Both fan grounds **and** ESP32 GND |
| 1N4007 diode (optional) | Across fan 2, stripe to the red side |

Before connecting the PWM wire, power the fan with it loose and measure it to
ground: it must read 5.5 V or less. If it reads higher, put an NPN transistor
between (D18 - 1k - base, emitter to ground, collector to the wire) and set
`PWM_INVERTED = true` in the sketch.

Never put 12 V on VIN, 3V3 or a D pin. A diode fitted backwards shorts the
12 V supply. For the permanent build, solder or use screw terminals and locking
plugs: a loose jumper reads as a stall, and a loose 12 V pin can short on the
case.

## Flash the ESP32

Firmware: `esp32/mi50_duo/mi50_duo.ino` (board "ESP32 Dev Module", esp32 core
3.0 or newer).

```bash
arduino-cli compile -b esp32:esp32:esp32 esp32/mi50_duo
arduino-cli upload -b esp32:esp32:esp32 -p /dev/ttyUSB0 esp32/mi50_duo
```

Bench check at 115200 baud: `SET pct=30 t=40 ttl=60` should slow fan 1. Fan 2
stops after 2 minutes of cool `SET` lines. With nothing sent for `ttl` seconds
both fans run full.

Hand test, for checking the parts (stop fan-bridge first, or its `SET` lines
keep coming):

| Line | What happens for 20 s (`sec=`, at most 60) |
|---|---|
| `TEST fan2=0` | Relay clicks, fan 2 stops |
| `TEST fan2=1` | Fan 2 runs |
| `TEST pct=30` | Fan 1 slows. `pct=0` asks it to stop; many PWM fans only crawl |
| `TEST off` | Back to normal at once |

A stalled fan 1, or a card at 82 °C or more, ignores the test.

## Install on Unraid

1. Plug the ESP32 into the server. Find it: `ls /dev/serial/by-id/`
2. Note the image you run now (`docker tag fan-bridge:latest fan-bridge:before-duo`)
   and copy your `data/settings.json` somewhere, so you can go back.
3. Update this checkout to the branch with this file, keep your own
   `docker-compose.yml` values (`ILO_HOST`, `/gpu/cardN` mounts, `.env`), then
   `docker compose up -d --build`.
4. Dashboard (port 5000), **Behaviour → Fan tiers**:

| Setting | Value |
|---|---|
| GPU fans ESP32 | `/hostdev/serial/by-id/usb-...` |
| Fan per card | empty (one duct for both cards) |
| Fans wired | `1` |
| Enabled (tiers) | on |
| Mode | assist |
| Assist start / full / release | 84 / 90 / 78 |
| Assist GPU fan % | 95 |
| Minimum while busy | 80 |
| Argos URL, Argos cards | keep what you have (gives a head start on queued work) |

5. Set the curve. The default curve is meant for big chassis fans and is too
   gentle for one small fan:

| °C | 50 | 60 | 68 | 74 | 80 | 95 |
|---|---|---|---|---|---|---|
| Fan % | 30 | 45 | 70 | 85 | 100 | 100 |

### Why these numbers

The MI50s heat fast. In readings from 2026-12-25 (chassis fans only, no duct)
both reached 80 °C in 26 to 38 seconds at 178 W, one peaked at 87 °C, and a
curve that only follows temperature was late. "Minimum while busy" starts the
fan when the work starts (a card over 100 W, or Argos has work queued), not when
the card is already hot. At a 130 W power cap the same cards held 74 to 76 °C,
which is the other lever if this is not enough. None of this is measured with
the duct fans yet.

## Check it before you trust it

- Load one card, then both. Fan 1 rises; fan 2 joins around 78 to 82 °C; junction stays
  under about 95 °C.
- Pull the USB lead under light load: both fans go full within 15 s, and iLO
  takes the curve.
- Unplug fan 1's tach wire: the dashboard says `fan 1 stalled`, fan 2 comes on
  and iLO takes the curve.
- With the ESP32 unreachable, iLO follows the same curve, so it gets loud under
  load. That is on purpose.
