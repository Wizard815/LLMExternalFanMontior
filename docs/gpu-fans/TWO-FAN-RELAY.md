# GPU fans: one duct, a main fan and a relay backup

One duct cools both MI50s. An ESP32 on the server's USB runs two fans, and
fan-bridge tells it how fast to go.

| Tier | What | When |
|---|---|---|
| 1 | Fan 1, 4-wire PWM | Always. Follows the fan curve on the hottest card |
| 2 | Fan 2, 2-wire on a relay | 82 °C, or 78 °C with fan 1 at 95 %+, or fan 1 stalled. Off after 2 min under 72 °C (all changeable) |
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

## Install on the server

Do it with the GPUs idle. The ESP32 is plugged into the server's USB; no other
computer is needed.

1. In the fan-bridge folder, move to the branch with this file and keep your own
   local changes:

   ```bash
   git fetch origin claude/project-thread-o3c63e
   git checkout claude/project-thread-o3c63e
   ```

   Git keeps your uncommitted edits. If it refuses the checkout because of one,
   stop there and save that file first. Then check that `ILO_HOST`, your
   `/gpu/cardN` mounts and `.env` are still yours.

2. Run the installer:

   ```bash
   sh tools/install_duo.sh
   ```

   It keeps the old image and `data/settings.json`, builds, flashes the ESP32,
   starts fan-bridge and writes the settings below. With more than one USB
   serial port, give the ESP32's: `sh tools/install_duo.sh /dev/serial/by-id/usb-...`.
   With the firmware already flashed: `FLASH=0 sh tools/install_duo.sh`.

While fan-bridge is stopped for the flash, iLO keeps the last fan minimum it was
given. If the flash fails, the installer starts fan-bridge again and says so.

To go back: check out your old branch, then
`docker tag fan-bridge:before-duo-<date> fan-bridge:latest`, copy the saved
`settings.json` back and `docker compose up -d`.

## Change it later, on the dashboard

No reflash needed. Port 5000, **Behaviour**. Speeds take 0 to 100 %. The dashboard
shows °F unless you switch it to °C.

| Setting | Installer sets | What it does |
|---|---|---|
| GPU fan curve (the chart) | 50:30, 60:45, 68:70, 74:85, 80:100, 95:100 | Fan 1 speed by temperature |
| Speed: auto / manual, Manual speed | auto | Manual holds one speed, 0 to 100 |
| Never below (auto) | 25 | Lowest speed in auto |
| Fan 2: auto / on / off | auto | |
| Fan 2 on / with fan 1 flat out / off under / for | 82 / 78 / 72 / 120 s | |
| All full at | 95 °C | |
| Minimum while busy | 80 | Spins fan 1 up when work starts |
| Mode, Start / Full / Release | assist, 84 / 90 / 78 | When iLO's chassis fans step in |
| iLO never below | 0 | A floor for the chassis fans, 0 to 100 |

What the settings cannot do:

- Manual gives way at the "Fan 2 on" temperature: the higher of manual and the
  curve runs.
- Fan 2 off is ignored on a hot card, a stalled fan 1, or with no temperature.
- A 4-wire fan at 0 % may still turn (the tested one does about 520 rpm). Below
  20 % the controller does not call a slow fan stalled.
- iLO only takes a minimum. 0 leaves the chassis fans at iLO's own speed; it
  cannot turn them lower than that.

## The ESP32 by hand

Firmware 2.0: `esp32/mi50_duo/mi50_duo.ino`, built as
`firmware/mi50_duo.bin` (esp32 core 3.3.0; flash at address 0x0). After a
change to the sketch, rebuild that file:

```bash
arduino-cli compile -b esp32:esp32:esp32 --output-dir /tmp/duo esp32/mi50_duo
cp /tmp/duo/mi50_duo.ino.merged.bin esp32/mi50_duo/firmware/mi50_duo.bin
```

Hand test at 115200 baud (stop fan-bridge first, or its `SET` lines keep coming):

| Line | What happens for 20 s (`sec=`, at most 60) |
|---|---|
| `TEST fan2=0` | Relay clicks, fan 2 stops |
| `TEST fan2=1` | Fan 2 runs |
| `TEST pct=30` | Fan 1 slows. `pct=0` asks it to stop; many PWM fans only crawl |
| `TEST off` | Back to normal at once |

A stalled fan 1, or a card at the "Fan 2 on" temperature or more, ignores the test.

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
