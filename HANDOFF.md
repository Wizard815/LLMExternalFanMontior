# HANDOFF: LLMExternalFanMontior (fan-bridge, was ilofanmonitorgpu)

State on 2027-01-01.

## What this is

Drives server fans from MI50 temperatures, and gives Argos an API for GPU power caps (`/api/power`). It also has ESP32 firmware for the drive-bay and GPU fans. Default branch: `ILO-AMD`. License: PolyForm Shield 1.0.0.

## State

- `ILO-AMD` = `bf68ec2`. Since PR 4 (one fan wired, firmware 1.5.0) it also has PR 7 (dashboard built around the duct fans, firmware 2.0 and the one-step install, fans speed up when a program appears on a GPU) and PR 8 (clock reads every 2 s, chassis fans ramp for an NVIDIA card with no fan).
- PR 9 (fail safe when the loop stops or a card stops reporting) is open. The 2027-01-01 review branch `claude/project-thread-v89u3x` contains it and adds: a watchdog for a stuck control loop, a safe iLO minimum on shutdown, heat ease no longer undone by the power API, ESP32 and JBOD link fixes, settings-file and log-flood fixes.
- 197 tests pass against fakes. **None of this has been tested in the server.** It changes cooling, so do task 1 before you deploy it. The server still runs `7673be6e0`; use that to go back.
- Python packages are pinned in `requirements.txt` and the base image is `rocm/rocm-terminal:6.4`. The image was built and the tests were run inside it on 2026-12-31, without GPUs or an ESP32.

## Branches

| Branch | What |
|---|---|
| `ILO-AMD` | HPE iLO server with AMD cards, the main line |
| `ATX-AMD` | Same tool for an ATX PC. A separate live variant, do not merge it into ILO-AMD |
| `ILO-CUDA` | NVIDIA variant |
| `claude/project-thread-laggr6` | PR 4, merged |
| `claude/project-thread-c502cl` | One small test fix (fake ESP32 pty in raw mode), unmerged and safe to take |
| `pre-mclk`, `temp`, `local/heat-ease` | Old snapshots |

## Next tasks, in order

1. **Before deploying `ILO-AMD`:** run `tools/gpufans_test.py` over USB and follow `docs/gpu-fans/ONE-FAN.md`. With the fan fitted, check that it follows the card's temperature, then pull the USB lead and check it goes to 100%. Deploy only with someone there to watch temperatures.
2. When the second fan arrives, change `gpu_fans_fitted` as that document says.
3. Confirm power caps really apply on the cards. The `/gpu/cardN` mounts must be writable, otherwise the Argos caps do nothing.
4. Port fixes both variants need from `ILO-AMD` to `ATX-AMD` by hand.

## Traps

- Fans are the only cooling for the cards and disks. Never leave fan control stopped, and keep the failsafe working.
- Tests: `pip install -r requirements-dev.txt`, then `python3 -m pytest tests`.
- Set the tokens in `.env`. If you set the power token, set it in Argos too, or its power calls get a 401.
- No IP addresses, server paths or tokens in this public repo.
- Keep the curve method. Do not replace it with fan targets.
- Never merge the three variants into each other.

## The live setup

- Do not deploy, restart or change live settings without the owner's OK. Tag the running image first, so there is a way back.
- The full notes with live paths are on the homelab NAS share, in `HomeLab/rocm` (start at `README.md`) and `HomeLab/handoff` (start at `START-HERE.md`). They are not here because they hold private details.
