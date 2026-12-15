# GPU fans: bring-up with one fan

You have one ducted fan for one MI50. This gets it wired, tested on the bench,
then running in the ML350 with fan-bridge. The second fan drops in later with
two settings and two wires.

Needs fan-bridge on ILO-AMD with `gpu_fans_fitted` (this branch) and ESP32
firmware **1.5.0** (`esp32/firmware/jbod-fans-1.5.0-esp32.bin`). 1.5.0 stores
which fans are wired (`fans=1`): empty headers get no PWM and are never called
stalled, even when fan-bridge is down and the board runs the failsafe. 1.4.0
also works (fan-bridge sends 0 to empty channels), but empty headers then
idle at 20 % PWM and read "stalled" in failsafe.

## Parts for today

- ESP32 DevKit (ESP32-WROOM, "ESP32 Dev Module"), with a USB data cable.
- The 4-pin PWM fan.
- 10 kΩ resistors: fit **all three** tach pull-ups now, so fan 2 and 3 just plug in.
- Inline fuse holder + fuse (size it below).
- A 4-pin fan header or extension to cut, perfboard, Dupont leads.
- For the bench only: any 12 V supply (a 12 V brick or a spare PSU's Molex).

Check the fan's label: amps at 12 V. Quiet fans pull 0.1-0.3 A; server-grade
92 mm fans can pull 1-2.5 A each at full speed. Fuse = total label amps of every
fan on that lead × 1.5, rounded up (e.g. two 0.6 A fans: 2 A). Re-check it when
fan 2 goes on the same lead.

## Wiring (fan 1 = GPIO25 PWM, GPIO32 tach)

```
 +12 V ──[fuse]──────────────── fan pin 2 (+12 V, yellow)
 GND ───────────────┬─────────── fan pin 1 (GND, black)
                    └─────────── ESP32 GND        <- must be joined
 ESP32 GPIO25 ───────────────── fan pin 4 (PWM, blue)
 3.3 V ─[10k]─┬─ ESP32 GPIO32 ─ fan pin 3 (tach, green)
 3.3 V ─[10k]─── GPIO33          (fan 2 tach, ready for later)
 3.3 V ─[10k]─── GPIO35          (fan 3 tach, ready for later)
 ESP32 USB ──── server USB port  (5 V power + data, nothing on VIN)
```

Header pins, looking at the socket: pin 1 is at the end next to the key.

What goes wrong:
- **Tach pulled up to 5 V or 12 V kills GPIO32.** 3.3 V pin only.
- **No common ground**: PWM is ignored and tach reads garbage. Fan GND and
  ESP32 GND must meet.
- **Powering VIN/5V as well as USB**: two 5 V sources fight. USB only.
- **12 V straight to a GPIO** (a slipped probe on the header) kills the board.
  Wire with the 12 V off.
- Fan won't slow down: some fans want PWM through a transistor (2N7000 or NPN,
  open drain) and `PWM_INVERTED 1` in the firmware. Most Noctua/Arctic/Delta
  PWM fans take 3.3 V logic straight.

## 1. Bench test (desk, not in the server)

1. Flash 1.5.0: https://espressif.github.io/esptool-js/ in Chrome, the
   `jbod-fans-1.5.0-esp32.bin` at address **0x0** (or
   `esptool --chip esp32 write-flash 0x0 jbod-fans-1.5.0-esp32.bin`). Flashing
   the full image at 0x0 wipes the saved settings (failsafe, token, Wi-Fi), so
   the board starts fresh. The banner then says `jbod-fans 1.5.0, failsafe 80%,
   fans wired: 1 2 3` until the bench test sets it to `1`.
   Checking a board that has already run against the full image always shows a
   digest mismatch (settings live inside that span); compare the app
   partition at 0x10000 with the `-ota.bin` instead.
2. Wire the fan as above, but 12 V from the bench supply. Join its GND to the ESP32.
3. ESP32 USB into a Linux PC (or the server). Find the port:
   `ls /dev/serial/by-id/`
4. Run the bench test from the repo (stdlib only, no installs):

   ```bash
   python3 tools/gpufans_test.py /dev/serial/by-id/usb-... --fans 1
   ```

   About 90 s. It runs the firmware self-test, sweeps fan 1 through 30/50/75/100 %
   (rpm must climb), checks the empty channels never read as stalled, then goes
   quiet and checks the ESP32 runs 100 % on its own after 5 s.
   "All checks passed" = wiring is good. Fan 2 and 3 saying "no tach signal" in
   the self-test is expected and skipped.

On a failure, the line says which wire to look at (tach, PWM, inverted, crossed).

## 2. In the ML350

1. Shut the server down and pull power. 12 V from the PDB through the fuse,
   as planned. Route the ESP32 USB lead to a rear or internal USB port.
2. Fit the fan on the duct of the card you want first. Note its PCI address:

   ```bash
   lspci -D | grep -i 'vega 20'
   ```

   `ls -l /sys/class/drm/card*/device` shows which cardN is which address.
   If you can't tell the two apart physically, fit the fan, then load one card
   in Argos and see whose junction climbs.
3. Boot. `ls /dev/serial/by-id/` on Unraid for the port name.
4. Bench-test once more in place, from inside the container (the GPU fans
   ESP32 field on the dashboard still blank, so fan-bridge isn't holding the port):

   ```bash
   docker exec -it fan-bridge python3 tools/gpufans_test.py /hostdev/serial/by-id/usb-... --fans 1
   ```

## 3. Turn it on in fan-bridge

Dashboard → Behaviour → **Fan tiers**:

| Setting | Value today |
|---|---|
| GPU fans ESP32 | `/hostdev/serial/by-id/usb-...` |
| Fan per card | `<pci of the fanned card>=1` |
| Fans wired | `1` |
| Enabled (tiers) | on |
| Mode | assist |

What you should see in the status line:
`GPU fans: fan 1 card1 25% at 52°C, card2 has no fan (iLO cools it)`.
The card without a fan makes iLO's chassis fans follow **its** curve, like
before the duct, so it's never worse off than today.

Without `Fans wired = 1` the empty channels 2 and 3 get asked for 25 %+, read
0 rpm, the firmware calls them stalled, and fan 1 sits at 100 % for good.

## 4. Checks before you trust it

- **Load**: run a model on the fanned card only (Argos). Fan 1 rises with its
  junction/HBM on the curve; card2's line stays on iLO.
- **Idle**: stop the model. Fan 1 holds for `hold_sec`, then steps down to
  the minimum (25 %).
- **Hot unfanned card**: load card2. The log says
  "card2 has no GPU fan: iLO follows its curve" and the chassis fans come up.
- **Pull the USB**: within 3 sends the tiers drop ("Fan tiers waiting: GPU fans
  ESP32 unreachable"), iLO follows the curve. The ESP32 itself (if it still
  has power) goes to 100 % after 15 s. Plug back in: tiers come back.
- **Restart the container**: the ESP32 resets (100 % for 2 s), then follows again.

Note your idle and load numbers (fan %, rpm, junction, HBM); they set the curve
once both fans are in.

## When fan 2 arrives

1. Wire it to GPIO26 (PWM) and GPIO33 (tach, the pull-up is already there).
2. Bench test: `tools/gpufans_test.py ... --fans 1,2`.
3. Dashboard: Fans wired `1,2`, Fan per card `<pci1>=1, <pci2>=2`.
   The "has no fan" line goes away and iLO goes back to assist only.
