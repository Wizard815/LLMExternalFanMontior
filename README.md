# ilofanmonitorgpu (fan-bridge)

[![License: PolyForm Shield 1.0.0](https://img.shields.io/badge/license-PolyForm%20Shield%201.0.0-blue)](LICENSE)

Drives HPE iLO chassis fans from GPU temperatures. iLO cannot see the
temperature of add-in GPUs like the AMD Instinct MI50/MI60, so on its own
it never spins the fans up for them. fan-bridge reads the GPU sensors every
second and raises iLO's global minimum fan speed when the GPUs get busy or
hot, then hands control back to iLO once they cool down.

Tested on iLO 5 (v3.14, HPE ML350 Gen10) with two MI50s (gfx906, ROCm).

It can also run a JBOD's drive-bay fans: three 140 mm fans on an ESP32,
driven from the drive temperatures, in a 3D-printed hinged hanger. See
[JBOD fans](#jbod-fans-esp32) below.

## Features

- **1 s polling straight from sysfs** (`/sys/class/drm/card*/device/hwmon`):
  edge, junction and HBM temperature, power and busy %. `rocm-smi` is the
  fallback.
- **Curve (default):** the fan minimum comes straight from a 6-point curve
  on the hottest of junction and HBM + `mem_offset_c`. Up is at once; coming
  down uses the hold, pace and handoff below. A curve you saved earlier is
  kept. *GPU fan control → Targets* switches to the experimental target mode
  described next. Presets store the curve and the targets.
- **Targets (experimental, `control_mode: "targets"`):** fan-bridge holds the hottest junction and the
  hottest HBM at or under their targets (85 °C each by default) with the
  least fan it can. MI50 junction throttles around 100-105 °C and HBM2 is
  rated to about 95 °C, so 85 °C still leaves 10+ °C. Under target, iLO runs
  the fans alone. A card's own limit (`temp*_crit`) always caps a target
  5 °C under it.
- **Smooth takeover (targets):** over target (or heading there fast, `predict_sec`),
  the minimum goes up `raise_pct_per_c` per degree over, at most every
  `raise_every_sec`. The first raise starts from what the fans are actually
  running, so it never lands under iLO's own speed and does nothing. If the
  temperature is already falling after a raise, it waits instead of adding
  more. `emergency_over_c` over a target: 100 % at once.
- **Settles instead of hunting (targets):** within `deadband_c` under target the speed
  stays put, so a long load ends up on one speed. Under bursty work (a chat,
  an agent loop) a speed that proved too low is remembered for
  `remember_sec` after the work stops, so it doesn't saw between two speeds.
- **Clean handoff:** once there's room it holds `hold_sec` (counted from the
  last time it was over target), then steps down. Steps are 3x slower while
  the GPUs are busy and come every `idle_step_down_sec` once nothing is
  loaded, or there's no work and it's 2 x `deadband_c` under target. As soon
  as the next step would be at or below what iLO runs on its own, control
  goes back to iLO.
- **Sees models load (optional):** with `argos_url` set, fan-bridge reads
  Argos's `/api/schedule/status`: what each MI50 holds and for which app,
  models loading, requests queued. Running, loading or queued counts as
  busy; nothing loaded on these cards counts as idle. See
  [Argos](#argos-optional).
- **Fast reads:** GPU sensors every `poll_sec` (0.5 s; sysfs reads take
  ~1 ms). iLO writes run on their own thread, so a slow iLO (0.3-2 s per
  PATCH) never delays the next read, and only the newest value is sent.
- **Presets:** Quiet (90/88 °C), Balanced (85/85), Performance (78/80, 30 %
  while busy), Max cooling (70/72, 60 % while busy), plus your own. One click
  to switch; editing a preset's values shows "Custom".
- **Live dashboard** at `:5000`: status, per-fan bars, 15-minute temperature
  and fan history with the target, per-GPU sensors against their targets
  and limits, what Argos has loaded, and settings that save as you edit
  them. Works on a
  phone, follows the OS light/dark setting.
- **Perf on demand (optional):** `power_dpm_force_performance_level` = `high`
  while the GPUs are in use, `auto` after `perf_idle_sec` idle. Needs the
  writable sysfs mounts below.
- **MCLK step (optional, off by default):** at container start, with the GPUs
  idle, raise the top memory clock state of the listed MI50s
  (`smcPPTable/FreqTableUclk/2` and `/3`, via [UPP](https://github.com/sibradzic/upp)).
  Backs up each pp_table first and restores it on any failure. Nothing is
  flashed: a reboot loads the stock VBIOS table.
- **Power API (optional):** `GET/POST /api/power` reads and sets each
  MI50's power cap and top core clock on the writable sysfs mounts, for
  Argos's Profiles -> Power. See [Power cap API](#power-cap-api).
- **Safety:** threads restart themselves after a crash; if GPU sensors vanish
  for `failsafe_after_polls` polls it sets `failsafe_fan_pct`, also when only one
  card stops reporting (until it reports again, or fan-bridge restarts if you
  took the card out); on start it
  reads the minimum iLO already has and holds/steps it down normally; settings
  are validated and written atomically; the Docker healthcheck fails if the
  loop stops polling. Without iLO credentials it runs in dry-run mode.

## How the fan control works

iLO 5 exposes one writable fan setting, the global minimum fan speed (the same
request iLO's own Administration -> Fan Settings dialog sends):

```
PATCH /redfish/v1/Chassis/1/Thermal
{"Oem":{"Hpe":{"FanPercentMinimum": <0-100>}}}
```

It raises the floor of every chassis fan at once; iLO's own thermal logic
still runs on top and can go higher. Per-fan control is not writable on this
firmware, and the host OS (Unraid included) has no access to the chassis fans
at all: they hang off the system board and only iLO drives them. A minimum
below what iLO is already running has no effect, which is why the dashboard
shows the actual fan speeds next to it.

## What else iLO 5 can do (probe)

`tools/ilo_probe.py` asks the iLO what it allows:

```bash
docker exec -it fan-bridge python3 tools/ilo_probe.py           # read-only
docker exec -it fan-bridge python3 tools/ilo_probe.py --write   # pause fan-bridge first, GPUs idle
```

It lists every fan, the `Oem.Hpe` fan settings this firmware has, and with
`--write` tries `FanPercentAdjust` (system-wide +/- %, in HPE's iLO 5 3.x
schema) at -10 and +10 and a per-fan PATCH, then restores everything. The
report goes to `/data/ilo_probe.json`.

What goes wrong: per-fan PATCHes are refused on iLO 5 (`PropertyNotWritable`).
The patched firmware that allows per-fan control exists only for iLO 4
(Gen8/Gen9). The host OS can't reach the fans at all, and the BIOS only has
Thermal Configuration (Optimal, Increased, Maximum, Enhanced CPU cooling).

## Setup

1. **Create an iLO user** for the script (not Administrator) with the
   *Login* and *Configure iLO Settings* privileges.
2. **Credentials:**
   ```bash
   mkdir -p secrets data
   cp ilo_creds.json.example secrets/ilo_creds.json   # then edit it
   ```
3. **Edit `docker-compose.yml`:** set `ILO_HOST`. Optionally add the writable
   GPU mounts (perf on demand, MCLK step) and the MCLK settings.
4. **Build and run:** `docker compose up -d --build`
5. **Dashboard:** `http://<host>:5000`

## Settings

All tuning lives in `data/settings.json` and in the dashboard; the loop
re-reads it every cycle. Main keys:

| Key | Default | Meaning |
|---|---|---|
| `control_mode` | `curve` | `curve` or `targets` (experimental) |
| `thresholds` / `mem_offset_c` | 6-point curve / 11 | curve mode: `[temp_c, fan_pct]` points, and how much hotter HBM counts |
| `target_c` / `hbm_target_c` | 85 / 85 | hottest junction / HBM is held at or under this (°C) |
| `deadband_c` | 5 | this far under target before stepping down |
| `emergency_over_c` | 8 | this far over a target: 100 % |
| `raise_pct_per_c` / `raise_every_sec` | 2.5 / 5 | how fast it goes up |
| `predict_sec` | 3 | look ahead along a rising temperature (0 = off) |
| `hold_sec` | 45 | after the last time over target, before stepping down |
| `step_down_sec` / `step_down_pct` | 20 / 5 | how fast it comes down (3x slower while busy) |
| `idle_step_down_sec` | 5 | step interval with nothing loaded, or no work and well under target |
| `remember_sec` | 60 | how long a speed that proved too low is kept after work stops |
| `load_power_w` / `load_busy_pct` | 100 / 50 | what counts as busy, per GPU |
| `busy_floor_pct` | 0 | minimum while busy, to spin up before the heat (0 = off) |
| `argos_url` / `argos_cards` / `argos_models` / `argos_poll_sec` | "" / "" / "" / 2 | see [Argos](#argos-optional) |
| `ilo_baseline_pct` | 0 | what iLO runs on its own (0 = learn it) |
| `min_fan_pct` | 0 | idle minimum (0 = iLO fully in control) |
| `quantize_pct` | 5 | round targets up to this step |
| `poll_sec` / `ilo_poll_sec` | 0.5 / 5 | GPU and iLO read intervals |
| `failsafe_fan_pct` / `failsafe_after_polls` | 60 / 5 | minimum when sensors vanish |
| `perf_control` | false | perf on demand on/off |
| `perf_idle_sec` | 600 | idle time before `auto` |
| `perf_busy_pct` / `perf_power_w` | 20 / 80 | what counts as "in use" |

From older versions, `load_floor_pct` is dropped on first load (its job is
now `busy_floor_pct`, off by default: the old 40 % load minimum was what spun
the fans up on every burst). The curve, `mem_offset_c` and saved presets are
kept.

API: `GET /api/state`, `GET /api/history?since=<ts>`,
`POST /api/settings` (any subset of the keys above, JSON),
`POST /api/presets/{apply,save,delete}` (`{"name": ...}`), `GET /api/fans`,
`GET /metrics` (Prometheus, see [Metrics](#metrics-prometheus)).

Environment (compose): `ARGOS_API_KEY` (only if Argos has API keys), `ILO_HOST`, `ILO_VERIFY_SSL`, `ILO_SECRETS_PATH`,
`SETTINGS_PATH`, `FAN_BRIDGE_MCLK` (MHz, or `off`), `FAN_BRIDGE_MCLK_PCI`
(comma-separated PCI addresses), `FAN_BRIDGE_MCLK_WAIT_SEC` (default 1800).

## Argos (optional)

GPU power and busy % only move once work has started. Argos knows earlier
and more clearly. Set *Behaviour → Argos → Address* (`argos_url`), for
example `http://argos:8080` when both containers share a Docker network, or
`http://<unraid-ip>:8081` from outside it. If Argos has API keys, put one in
`ARGOS_API_KEY`: scheduler access `read` (the default) is enough.

Every `argos_poll_sec` fan-bridge reads `GET /api/schedule/status`: what is
loaded or loading on which card, which app is using each model, every
request in flight, models loading and requests queued for one. Only models
on these MI50s count:

- **A request running (or held), a model loading, or requests queued for
  one:** busy. The fans don't step down mid-answer, and `busy_floor_pct`
  (if set) spins them up before the heat arrives.
- **Loaded, nothing running:** normal step-down.
- **Nothing loaded on these cards:** idle. Hold is skipped and the fans come
  down every `idle_step_down_sec`.

The dashboard shows, on each GPU, what Argos has on it and for which app.

Which models count:

- **VRAM pool on** (Argos lists each model's cards): `argos_cards` says which
  Argos cards are these MI50s, as `0=card1, 1=card2` (Argos card id = this
  server's sysfs card, for the per-GPU view) or just `0,1`. Empty: every card
  on this machine. Cards on a GPU node (`pc2:0`) never count.
- **Pool off:** `argos_models`, a comma list of model-name fragments (empty =
  every model).

What goes wrong:

- **The wrong cards count.** Argos numbers cards its own way (the order its
  telemetry lists them); with the P4 in the box, check *Argos → Schedule*
  which id each MI50 has and set `argos_cards`. Leaving it empty counts the
  P4's models too, which keeps the fans "busy".
- **403:** the key has scheduler access `none`; set it to `read`.
- **Argos unreachable, or its engine down:** the dashboard says so, and the
  loop falls back to the GPUs' own power and busy %. Facts older than 15 s
  are ignored.
- **Older Argos or llama-swap** (no `/api/schedule/status`): `GET /running`
  and `GET /api/inflight` are used instead, with `argos_models` only and no
  per-GPU view.
- **LiteLLM** can't help: it routes requests but doesn't load models or know
  which GPU they run on. Point fan-bridge at Argos behind it.

## Power cap API

Argos (Profiles -> Power) sets a power cap and, optionally, a top core
clock per model profile. Inside its container `/sys` is read-only, so it
sends them here: fan-bridge already has each GPU's sysfs device dir mounted
writable (the same `/gpu/cardN` mounts perf-on-demand uses).

```
GET  /api/power   -> {"cards": [{pci, cap_w, cap_min_w, cap_max_w, cap_default_w,
                                 sclk_levels_mhz, sclk_limit_mhz, junction_c, ...}],
                      "guard_c": 95, "fans": {...}}
POST /api/power   {"cards": {"0000:03:00.0": {"cap_w": 180, "sclk_mhz": null}}}
```

`cap_w: null` writes the card's default cap back; `sclk_mhz: null` lifts a
clock limit. A number sets `power_dpm_force_performance_level` to `manual`
and keeps the `pp_dpm_sclk` levels at or below it.

- **A raise is refused** (a higher cap, or a clock limit lifted) while the
  control temperature is at or above `POWER_GUARD_C` (default 95) or the loop
  is in failsafe. A cut always goes through.
- The cap stays inside the card's own `power1_cap_min` / `power1_cap_max`.
- While a card has a clock limit, perf-on-demand leaves that card alone;
  lifting the limit hands it back.
- Set `FAN_BRIDGE_POWER_TOKEN` to require the same value in an
  `X-Power-Token` header (Argos: Settings -> GPU power -> fan-bridge power
  token). Without it, anyone who can reach port 5000 can change the caps.
- Nothing persists: a reboot brings back the BIOS values.

## Metrics (Prometheus)

`GET /metrics` returns the live state in the Prometheus text format, for
Prometheus, Grafana Agent, or Overseer's `fanbridge` collector. It reads the
same in-memory state as `/api/state`: no iLO or ESP32 request is made per
scrape, so scraping every 15-30 s costs nothing.

```yaml
# prometheus.yml
scrape_configs:
  - job_name: fan-bridge
    scrape_interval: 15s
    static_configs:
      - targets: ["192.168.20.5:5000"]
```

| Metric | Labels | Meaning |
|---|---|---|
| `fanbridge_gpu_edge_celsius`, `_junction_celsius`, `_hbm_celsius` | `card`, `pci` | GPU sensors |
| `fanbridge_gpu_power_watts`, `fanbridge_gpu_busy_percent` | `card`, `pci` | load |
| `fanbridge_gpu_loaded` | `card`, `pci` | 1 while the GPU counts as under load |
| `fanbridge_control_celsius`, `fanbridge_control_target_celsius` | | GPU sensor closest to its target, and that target |
| `fanbridge_over_target_celsius`, `fanbridge_predicted_celsius` | | how far over (negative = room left), and looked ahead |
| `fanbridge_target_fan_percent` | | fan minimum fan-bridge asks for |
| `fanbridge_busy` | | 1 while the GPUs (or Argos) say work is on |
| `fanbridge_argos_up`, `_models_loaded`, `_inflight` | | Argos link and what it reports (only while `argos_url` is set) |
| `fanbridge_applied_fan_percent` | | fan minimum iLO has accepted |
| `fanbridge_ilo_floor_percent` | | fan minimum as read back from iLO |
| `fanbridge_baseline_fan_percent` | | what iLO runs on its own |
| `fanbridge_ilo_fan_percent` | `fan` | actual speed of each chassis fan |
| `fanbridge_ilo_ambient_celsius` | | iLO ambient sensor |
| `fanbridge_phase` | `phase` | 1 for the current phase (`ilo`, `raise`, `steady`, `hold`, `ramp`, `emergency`, `failsafe`, ...) |
| `fanbridge_takeover` | | 1 while fan-bridge holds the fans above iLO's own speed |
| `fanbridge_ilo_write_seconds`, `fanbridge_detect_to_applied_seconds` | | timing of the last raise |
| `fanbridge_jbod_fan_rpm`, `fanbridge_jbod_fan_stalled` | `fan` | JBOD fans (only while JBOD control is on) |
| `fanbridge_jbod_drive_celsius` | `drive`, `device` | drive temps (left out while a drive is spun down) |
| `fanbridge_jbod_sent_fan_percent`, `_probe_celsius`, `_esp_up` | | JBOD fan speed, ESP32 probe, link |

What goes wrong:

- **A value is missing, not 0.** Unknown values (no sensor, no iLO readback
  yet, a spun-down drive) are left out, so graphs show a gap instead of a
  false 0. In dry-run (no iLO credentials) the `ilo_*` metrics never appear
  and `fanbridge_dry_run` is 1.
- **iLO reports fan speed in percent, not rpm.** Only the JBOD fans have rpm.
- **It is open like the other reads**, even with `FAN_BRIDGE_TOKEN` set.
  It shows temperatures and fan speeds, nothing that changes anything. Don't
  publish port 5000 outside your LAN.
- `fanbridge_ilo_write_seconds` is only updated by raises. A slow iLO shows
  there first.

## Who can change things

Reading (`/api/state`, `/api/history`, `GET /api/power`, `/api/fans`, `/metrics`) is open
to anyone who can reach port 5000. Set `FAN_BRIDGE_TOKEN` in a `.env` next to
`docker-compose.yml` (the compose file reads every token from there) so that
changing anything needs it:

```sh
# .env
FAN_BRIDGE_TOKEN=<openssl rand -hex 24>
FAN_BRIDGE_POWER_TOKEN=<another one; the same value in Argos -> Profiles -> Power>
JBOD_TOKEN=<API_TOKEN from the ESP32's secrets.h>
FAN_BIND=0.0.0.0   # or 127.0.0.1 / this host's LAN address
```

- Settings, presets, the JBOD self-test and `POST /api/power` then need an
  `X-Fan-Token` header with the same value. The page asks for it once and
  keeps it in that browser.
- `X-Power-Token` (`FAN_BRIDGE_POWER_TOKEN`) still works for `POST /api/power`
  only, so Argos needs no change. Set both, or Argos gets a 401 on power.
- **Without it**, anyone on your network can raise the GPU targets, and can
  set `jbod_host` to their own machine, which is then sent `JBOD_TOKEN`.
  The log says so at every start.
- A change that another web page starts (Sec-Fetch-Site cross-site or
  same-site, or an `Origin` that is not this host) is refused with 403, token
  or not, so a page open in your browser cannot drive the fans. Argos and
  scripts are not browsers and are not affected.

## JBOD fans (ESP32)

For a JBOD whose own fans can't be controlled (an HPE D3600 here), this
replaces them with three 140 mm PWM fans on an ESP32. They hang in a hinged
duct in front of the drive bays, from a printed 1U tray.

- **Build guide (parts list, wiring diagram, flashing, assembly): [docs/jbod/GUIDE.md](docs/jbod/GUIDE.md)**
- Ready-to-flash firmware: `esp32/firmware/` (Wi-Fi is set on a setup page, no compiling)
- Tick-box checklist with blanks for your measurements: [hardware/jbod-hanger/CHECKLIST.md](hardware/jbod-hanger/CHECKLIST.md)
- Unraid host survey (read-only; run first): `tools/jbod_survey.sh`
- Firmware, wiring and flashing: [esp32/README.md](esp32/README.md)
- Printable hanger (OpenSCAD and STLs): [hardware/jbod-hanger/README.md](hardware/jbod-hanger/README.md)
- Server side (`jbod.py`) runs in the same container:
  - Every `jbod_poll_sec` it reads the drive temps and works out a speed from
    the JBOD curve (hottest drive → %).
  - Up is immediate; down is hold, then step.
  - It POSTs the speed to the ESP32. If the ESP32 stops hearing from it, it
    goes to its own failsafe speed.
- Drive temps come from Unraid's `disks.ini` (mounted read-only; never wakes a
  disk) or from `smartctl -n standby` (needs a privileged container). For
  `disks.ini`, set *Settings → Disk Settings → Tunable (poll_attributes)* to
  60. The default refresh is much slower.
- Which drives count: by default, the ones behind a SAS expander (the JBOD),
  or all of them if none are. You can also list them by name, device or
  serial in the dashboard.
- Setup:
  1. Flash the ESP32.
  2. Set the same token as `JBOD_TOKEN` in `docker-compose.yml` and
     `API_TOKEN` in `secrets.h`.
  3. Rebuild the container.
  4. In the dashboard, open *Behaviour → JBOD fans*, turn it on and enter the
     ESP32's address.

## Fan tiers: GPU fans first, iLO as the counterweight (`assist_enabled`)

Off by default. For a fan on each MI50, driven by an ESP32 with the same
firmware as the JBOD fans (`esp32/jbod_fans`, set `gpu_fans_host` and
`GPU_FANS_TOKEN` or `JBOD_TOKEN`). With tiers on, the fan curve drives the GPU
fans (never below `gpu_fans_min_pct`), and iLO's chassis fans become the
assist (`assist.py`, the same file on ATX-AMD). Two modes:

- `assist_mode: assist` (counterweight): iLO steps in once a card is at
  `assist_start_c` (90) and the GPU fans are at `assist_gpu_fan_pct` (95) or
  more, ramping from `assist_min_pct` (40) to 100 % at `assist_full_c` (95).
  Past `assist_full_c` it steps in whatever the GPU fans read. It stays on until
  the card has been under `assist_release_c` (86) for `hold_sec`, then steps
  down and hands back to iLO.
- `assist_mode: curve`: iLO follows its own curve, `system_thresholds`, next to
  the GPU fans' curve, all the time.

A fan per card: `gpu_fans_cards` maps each MI50 (PCI address) to its ESP32
fan channel, e.g. `0000:88:00.0=1, 0000:b1:00.0=2`. Each mapped fan then runs
its own card's curve (same curve, look-ahead limit, hold and step-down), so a
busy card's fan comes up while the idle card's stays quiet. Unmapped channels,
and a card whose sensors can't be read, get the hottest card's speed. The
assist still looks at the hottest card and its own fan. Per-fan speeds need
ESP32 firmware 1.3.0 (`POST /set?pcts=40,70,25`); 1.2.0 ignores them and runs
every fan at the highest of them.

Fewer fans than cards (bring-up with one fan): set `gpu_fans_fitted` to the
channels that have a fan wired, e.g. `1`, and map only that card in
`gpu_fans_cards`. What goes wrong without it: the empty channels are asked for
25 % or more, read 0 rpm, and the firmware calls them stalled, which puts the
real fan at 100 % for good. With it, empty channels are sent 0 (the firmware
runs 20 % into nothing and never judges a stall under 25 %). A card with no fan
of its own (not mapped, or mapped to an empty channel) makes iLO's chassis fans
follow that card's curve, with the usual hold and step-down, on top of the
assist. The dashboard says "card2 has no fan (iLO cools it)". When the second
fan is in, set `gpu_fans_fitted` to `1,2` and map the second card.

Over USB instead of Wi-Fi (the ML350 has none): flash firmware 1.4.0 or newer (1.5.0 for `gpu_fans_fitted` on the board), plug the
ESP32 into a server USB port, and set `gpu_fans_host` to its port as the
container sees it, e.g.
`/hostdev/serial/by-id/usb-Silicon_Labs_CP2102_USB_to_UART_Bridge_Controller_0001-if00-port0`
(`ls /dev/serial/by-id/` on the host). The compose file shares the host's
`/dev` as `/hostdev` and only allows USB serial ports, so the container starts
with or without the ESP32 and survives a replug. fan-bridge sends
`SET pct=.. pcts=.. ttl=.. fs=..` lines at 115200 baud, no token. The first
open resets most DevKits, which run 100 % for 2 s while they boot.

What goes wrong: if the ESP32 can't be reached for 3 sends in a row, the tiers
drop and iLO follows the curve again, as if assist were off. The ESP32 runs
`gpu_fans_failsafe_pct` (100) by itself once it hasn't heard from fan-bridge
for `gpu_fans_ttl_sec`. If the control loop
sticks or crashes, fan-bridge stops those keep-alives, so the same failsafe
runs. While paused, the fans keep their speed and the ESP32 still gets the card
temperature. With tiers
on, heat ease counts the fans as maxed once the GPU fans and the iLO assist are
both at 100 %.

## Core clock steps

From `heat_core_c` (93) on the junction, heat ease drops one top core clock
state every `heat_core_step_sec`, up to `heat_core_max_steps`, whether or not
the fans are maxed. At 2 C above it, the first state goes at once. States come
back once the card is 4 C or more under. Work keeps running, only slower. Put
`guard_limit_c` well above it, or the guard restarts the containers first.

## Thermal guard (optional)

A last line of defence behind the fans, off by default. The fans go to 100 % at
`target_c + emergency_over_c` (93 °C by default) first; the guard sits above that. When any GPU's
junction temperature reaches `guard_limit_c` (default 100 °C; HBM: `guard_memory_c`, 93), `guard.py`
restarts (or stops) the containers in `guard_containers`, so a runaway
inference job is cut off even if the fans cannot keep up. Restart suits
on-demand engines such as Argos sidecars: the model is killed, the container's
sshd comes straight back, and the next request loads it again once the card
has cooled.

- It acts once per overheat: after a trip it waits until every card is back
  below the limit, and at least `guard_cooldown_sec` (default 60 s), before it
  can trip again. No restart loops.
- It acts on every container in `guard_containers` (a restart starts a stopped
  one, so list only containers that are meant to be running).
- It talks to Docker through `fan-bridge-docker-proxy`, a socket proxy that
  allows only `POST /containers/<name>/(stop|restart|kill)` (`POST=1`,
  `ALLOW_RESTARTS=1`, `CONTAINERS=0`): no listing, no create, no exec, no
  images. The proxy checks `POST` before `ALLOW_RESTARTS`, so `POST=0` would
  refuse the restart; `CONTAINERS=1` would open every `/containers` path.
  Leave `GUARD_DOCKER_URL` unset and the guard only logs what it would have done.

| Setting | Default | Meaning |
|---|---|---|
| `guard_enabled` | `false` | Turn the guard on |
| `guard_limit_c` | `100` | Junction temperature that trips it (60–110) |
| `guard_rise_c` | `3` | Also trips this close under the limit when the junction rose this much in 1 s (0 = off) |
| `guard_cooldown_sec` | `60` | Shortest time between two trips |
| `guard_action` | `restart` | `restart` or `stop` |
| `guard_containers` | `[]` | Container names, e.g. `["quartz", "llaminar", "maya"]` |

Set them on the dashboard (*Behaviour → Thermal guard*) or with `POST /api/settings`, e.g.
`curl -X POST -H 'Content-Type: application/json' -d '{"guard_enabled":true,"guard_containers":["quartz","llaminar","maya"]}' http://<host>:5000/api/settings`.
`/api/state` shows `guard_trips`, `guard_armed` and `guard_last_result`.

## Notes

- Temperatures show in °F by default; the °F/°C button in the header switches.
  Internally (sensors, settings.json, curves, API) everything is Celsius.

- Tests: `python3 -m pytest tests`.

- Logs: `docker logs -f fan-bridge`, or the Log card on the dashboard.
- If a different iLO/firmware rejects the PATCH (`PropertyNotWritable`),
  capture the request iLO's own fan dialog sends (browser F12 -> Network) and
  update `ilo_fan.py` to match.
- The MCLK step and perf on demand write GPU sysfs files. Test any memory
  clock by hand first (perplexity unchanged, no RAS/dmesg errors, sane
  temperatures) before letting the container apply it at every start.

## License

fan-bridge is source-available under the
[PolyForm Shield License 1.0.0](LICENSE). You can read, run, change and share
it for free, including at work. You can't sell it or offer it as a competing
product or hosted service without permission: open an issue titled
"License request" to ask. [docs/LICENSING.md](docs/LICENSING.md) explains it
in plain English. Versions published before the switch stay under MIT.

## An NVIDIA card on the chassis fans (Tesla P4)

A card with no fan of its own makes iLO pulse the chassis fans as it heats up.
Run one fan-bridge for both: iLO takes only one minimum, so two bridges would
overwrite each other. The higher of the MI50 side and the NVIDIA side wins.

1. Give the container the card: `runtime: nvidia`, `NVIDIA_VISIBLE_DEVICES=all`
   and `NVIDIA_DRIVER_CAPABILITIES=utility` (see `docker-compose.yml`).
2. Rebuild, then turn on "NVIDIA card on the chassis fans" in Settings.

While the card works, the chassis minimum rises to 45 %, holds two minutes,
then steps down. Hotter than 75 °C it climbs toward 100 %. If nvidia-smi stops
answering, fan-bridge asks nothing for the card and iLO cools it as before.
