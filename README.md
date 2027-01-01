# Fan Monitor (ATX)

Drives an ordinary ATX motherboard's fans from GPU temperatures. The board's
fan curves only know CPU and board sensors, not the temperature of an add-in
GPU like the AMD Instinct MI50, so on their own they never spin up for it.
Fan Monitor reads the GPU sensors ten times a second, takes the fans you list
when the GPU needs more air than the board gives it, and hands them back to
the board's own curve once the GPU cools down.

This is the `fanmonitor-atx` branch of fan-bridge, cut down to ATX only (no
iLO). Built for **codebox**: MSI PRO B760-P WIFI DDR4 (NCT6687D fan chip), one
MI50 16 GB in a cramped case, its fan on System Fan #2.

## How it works

- **One curve, one floor.** The control temperature is the hottest of
  junction and HBM + `mem_offset_c` across all GPUs. The curve maps it to a
  fan floor in percent.
- **Taking and handing back.** Below the board's own duty nothing happens.
  When the floor needs to be higher, the listed PWM channels switch to manual
  (`pwmN_enable = 1`) and run at the floor, never below what the board had them
  at. Coming down, it holds for `hold_sec` (the timer waits while temps still
  rise), steps `step_down_pct` every `step_down_sec`, and gives the channels
  back (`pwmN_enable = 2`) as soon as the next step would be at or below the
  board's own duty. On a normal container stop the fans are handed back too.
- **Fast takeover:** load (`load_power_w` / `load_busy_pct`) jumps the fans to
  `load_floor_pct` before the heat arrives, and while the temperature climbs the
  curve is read `predict_sec` ahead along the trend.
- **Only the fans you list are touched.** The CPU fan and anything else stay on
  the board's curve; the dashboard shows them all, with RPM.
- **Live dashboard** at `:5000`: status, fan bars with RPM, 15-minute
  temperature and fan history, per-GPU sensors, a draggable curve, presets and
  settings that save as you edit them.
- **Safety:** threads restart themselves after a crash; if GPU sensors vanish
  for `failsafe_after_polls` polls the floor goes to `failsafe_fan_pct` (also
  when only one card stops reporting); if the fan loop is silent for 30 s every
  driven fan goes to 100%; on start
  it adopts whatever the fans are held at and steps down normally. If the fan
  chip is missing or not writable it runs in dry-run mode (decisions shown,
  nothing set). The optional thermal guard (below) restarts or stops named
  containers if the GPU still overheats.

## Setup

1. **Fan driver on the host.** The kernel's `nct6683` only reads MSI fan
   chips. Install the [nct6687d](https://github.com/Fred78290/nct6687d) DKMS
   driver (Secure Boot must be off, or sign the module):
   ```bash
   sudo apt install dkms build-essential linux-headers-$(uname -r)
   git clone https://github.com/Fred78290/nct6687d && cd nct6687d && sudo make dkms/install
   echo nct6687 | sudo tee /etc/modules-load.d/nct6687.conf
   echo "blacklist nct6683" | sudo tee /etc/modprobe.d/blacklist-nct6683.conf
   sudo modprobe -r nct6683; sudo modprobe nct6687
   ```
2. **Find your channels.** Labels and live RPM:
   ```bash
   F=$(dirname $(grep -l ^nct6687 /sys/class/hwmon/hwmon*/name))
   for f in $F/fan*_input; do n=${f%_input}; echo "$(basename $n) $(cat ${n}_label): $(cat $f) rpm"; done
   readlink -f $F/device     # e.g. /sys/devices/platform/nct6687.2592
   ```
   To be sure which fan cools the GPU, set one channel to full for a few
   seconds and watch which RPM changes:
   `echo 1 | sudo tee $F/pwm4_enable; echo 255 | sudo tee $F/pwm4; sleep 10; echo 2 | sudo tee $F/pwm4_enable`.
3. **Edit `docker-compose.yml`:** `ATX_FANS` (channels) and the `/fanchip`
   bind source (the platform dir from step 2).
4. **Build and run:** `docker compose up -d --build`
5. **Dashboard:** `http://<host>:5000`

The container needs the fan chip's sysfs dir writable. Docker mounts `/sys`
read-only, so only that one dir is bound read-write at `/fanchip`.

Environment: `ATX_HWMON` (default `nct6687`), `ATX_HWMON_ROOTS` (default
`/fanchip,/sys/class/hwmon`), `ATX_FANS` (required, e.g. `4,6`),
`ATX_AMBIENT_LABEL` (default `System`), `ATX_AUTO_ENABLE` (the board's automatic
`pwmN_enable` value, default `2`), `SETTINGS_PATH`, `FAN_BRIDGE_MCLK`,
`FAN_BRIDGE_MCLK_PCI`, `FAN_BRIDGE_MCLK_WAIT_SEC`, `GUARD_DOCKER_URL`.

## Settings

All tuning lives in `data/settings.json` and in the dashboard; the loop
re-reads it every cycle. Main keys:

| Key | Default | Meaning |
|---|---|---|
| `thresholds` | 6-point curve | `[temp_c, fan_pct]` points on control temp |
| `predict_sec` | 4 | look ahead along a rising temperature (0 = off) |
| `board_baseline_pct` | 0 | what the board runs the listed fans at on its own (0 = learn it) |
| `load_power_w` / `load_busy_pct` | 100 / 50 | what counts as "under load" |
| `load_floor_pct` | 80 | fan floor while under load (0 = off) |
| `hold_sec` | 60 | hold before stepping down |
| `step_down_sec` / `step_down_pct` | 15 / 5 | how fast it steps down |
| `min_fan_pct` | 0 | idle minimum (0 = the board fully in control) |
| `quantize_pct` | 5 | round targets up to this step |
| `poll_sec` / `fan_poll_sec` | 0.1 / 2 | GPU and fan readback intervals |
| `max_step_pct` | 10 | the look-ahead lifts the curve by at most this much over the measured temp |
| `idle_step_down_sec` | 5 | step interval once Argos says nothing is loaded (no hold either) |
| `fan_cap_pct` / `fan_cap_release_c` | 100 / 98 | highest floor asked for (100 = no cap); lifted at the release temp, in failsafe, and for `hold_sec` after |
| `argos_url` / `argos_cards` / `argos_models` / `argos_poll_sec` | off | Argos watch (below) |
| `mem_offset_c` | 11 | HBM counts as this much hotter (null = ignore HBM) |
| `failsafe_fan_pct` / `failsafe_after_polls` | 60 / 5 | floor when sensors vanish |
| `gpu_proc_floor_pct` / `gpu_proc_boost_sec` | 35 / 30 | GPU fan minimum while a program holds a GPU; a new program counts as busy this long (slower step-down, no load floor) |
| `perf_control` | false | perf on demand on/off |

Default curve and presets are tuned for codebox, where the board idles the
fans at ~60% and the MI50 heats ~1 °C/s under load: Balanced is
`50→60, 60→70, 67→80, 73→90, 78→100 %`. Settings files from the iLO version
still load: `ilo_baseline_pct` and `ilo_poll_sec` are read as
`board_baseline_pct` and `fan_poll_sec`.

API: `GET /api/state`, `GET /api/history?since=<ts>`,
`POST /api/settings` (any subset of the keys above, JSON),
`POST /api/presets/{apply,save,delete}` (`{"name": ...}`), `GET /api/fans`,
`GET /metrics` (Prometheus), `GET`/`POST /api/power` (below).

Set `FAN_BRIDGE_TOKEN` and every write needs it in the `X-Fan-Token` header
(the dashboard asks for it once). Reads stay open.

## Argos (optional)

With `argos_url` set, fan-monitor reads Argos's `GET /api/schedule/status`
every `argos_poll_sec`. A request in flight, a model loading or a queued
request counts as busy: the load minimum comes on and steps down come 3x
slower, so the blower doesn't saw mid-answer. Nothing loaded on this card is
idle: hold is skipped and steps come every `idle_step_down_sec`.
`argos_cards` says which Argos card id is this MI50 (`0=card2`); empty means
every card on this machine. A key with scheduler access `read` goes in
`ARGOS_API_KEY`. If Argos is down, the GPU's own power and busy % are used.

## Power, clocks and HBM clock (needs the /gpu mount)

`docker-compose.yml` binds the MI50's sysfs dir
(`/sys/bus/pci/devices/0000:03:00.0`) writable at `/gpu/mi50-03`. Only dirs
whose PCI id is an MI50/MI60 (0x66a0-0x66af, so both the Radeon VII vBIOS and
the stock MI50 vBIOS) are touched.

- **`/api/power`** (`power.py`), for Argos's Profiles → Power. `GET` lists
  each card by PCI address with its cap, allowed range, clock levels and
  temperatures. `POST {"cards": {"0000:03:00.0": {"cap_w": 150, "sclk_mhz": 1500}}}`
  sets the cap (`power1_cap`, within min and max) and a top core clock
  (`manual`, then `pp_dpm_sclk` levels). `null` means stock cap / no limit.
  A raise is refused while the control temperature is at or above
  `POWER_GUARD_C` (95) or the loop is in failsafe; a cut always works.
  `FAN_BRIDGE_POWER_TOKEN`, when set, must come in `X-Power-Token`. Nothing
  is written at start-up, so the boot-time cap (135 W on codebox, from udev)
  stays until something asks for another.
- **Perf on demand** (`perf.py`, `perf_control`): `high` while the GPU is busy,
  `auto` after `perf_idle_sec` idle; any error goes back to `high`. A card
  with a clock limit from `/api/power` is left alone until the limit lifts.
- **MCLK step** (`mclk.py`, `FAN_BRIDGE_MCLK`, off by default): once per
  start, with the GPU idle, writes `smcPPTable/FreqTableUclk/2` and `/3` to
  the target MHz for the cards in `FAN_BRIDGE_MCLK_PCI` (matched by PCI
  address). `pp_table` is backed up to `/data/pp_backup` and written back on
  any failure. After flashing the stock MI50 vBIOS, `FAN_BRIDGE_MCLK=1000`
  brings HBM back to 1000 MHz.

## GPU fan first, system fans as the counterweight (`assist_enabled`)

Off by default. On, the fans split into two groups: the GPU fan (the owned
channel, `ATX_OWNED_FANS`) follows the fan curve and everything above, and the
case fans (`ATX_FANS`) stay with the board until they're needed
(`assist.py`, the same file on ILO-AMD). Two modes:

- `assist_mode: assist` (counterweight): the case fans step in once the card is
  at `assist_start_c` (90) and the GPU fan is at `assist_gpu_fan_pct` (95) or
  more, ramping from `assist_min_pct` (40) to 100 % at `assist_full_c` (95).
  Past `assist_full_c` they step in whatever the GPU fan reads. They stay on
  until the card has been under `assist_release_c` (86) for `hold_sec`, then
  step down and hand back.
- `assist_mode: curve`: the case fans follow their own curve,
  `system_thresholds`, next to the GPU fan's curve, all the time.

Then heat ease (below) once every driven fan is at 100 %, then the guard.

## Heat ease and evidence

`heat.py`: when every fan fan-monitor drives is at 100 % (blower, and the case
fans too with assist on) and the card stays at `heat_junction_c` (97) or HBM
`heat_memory_c` (90) for `heat_after_sec`, it unpins the clocks (perf level
`manual` with every core level allowed), then drops the top HBM state. At
`heat_hard_*` it steps at once, whatever the fans do. It goes back one step
after `heat_relax_sec` cool under load, or straight to normal once idle and
cool. `evidence.py` writes a sample every `evidence_sec` and every log line to
`/data/evidence/`, fsynced, so a crash doesn't take them with it.

## Core clock steps

From `heat_core_c` (93) on the junction, heat ease drops one top core clock
state every `heat_core_step_sec`, up to `heat_core_max_steps`, whether or not
the fans are maxed. At 2 C above it, the first state goes at once. States come
back once the card is 4 C or more under. Work keeps running, only slower. Put
`guard_limit_c` well above it, or the guard restarts the containers first.

## Thermal guard (optional)

A last line of defence behind the fan curve, off by default. When any GPU's
junction temperature reaches `guard_limit_c` (default 100 °C; HBM: `guard_memory_c`, 93), `guard.py`
restarts (or stops) the containers in `guard_containers`, so a runaway
inference job is cut off even if the fans cannot keep up. Restart suits
on-demand engines such as Argos's llama sidecars (`llama-rocm` on codebox):
the model is killed, the container's sshd comes straight back, and the next
request loads it again once the card has cooled.

- It acts once per overheat: after a trip it waits until every card is back
  below the limit, and at least `guard_cooldown_sec` (default 60 s), before it
  can trip again.
- It talks to Docker through `fan-monitor-docker-proxy`, a socket proxy that
  allows only `POST /containers/<name>/(stop|restart|kill)`: no listing, no
  create, no exec, no images. Leave `GUARD_DOCKER_URL` unset and the guard
  only logs what it would have done.

| Setting | Default | Meaning |
|---|---|---|
| `guard_enabled` | `false` | Turn the guard on |
| `guard_limit_c` | `100` | Junction temperature that trips it (60–110) |
| `guard_rise_c` | `3` | Also trips this close under the limit when the junction rose this much in 1 s (0 = off) |
| `guard_memory_c` | `93` | HBM temperature that trips it |
| `guard_cooldown_sec` | `60` | Shortest time between two trips |
| `guard_action` | `restart` | `restart` or `stop` |
| `guard_containers` | `[]` | Container names, e.g. `["llama-rocm"]` |

## Notes

- Tests: `python3 -m pytest tests`.
- Logs: `docker logs -f fan-monitor`, or the Log card on the dashboard.
- If the container is killed hard (not a normal stop), the listed fans stay at
  their last manual duty until it starts again or you run
  `echo 2 > /sys/class/hwmon/hwmonN/pwmM_enable`.
- In a cramped case the fans may not be enough at the GPU's full power. On
  codebox the MI50 holds ~76 °C at 90 W but reaches 95 °C within 75 s at 120 W
  with every fan at 100%, so the power cap matters as much as the curve.
