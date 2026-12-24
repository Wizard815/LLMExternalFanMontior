# HANDOFF: LLMExternalFanMontior (fan-bridge, was ilofanmonitorgpu)

State on 2026-12-24.

## What this is

Drives server fans from MI50 temperatures, and gives Argos an API for GPU power caps (`/api/power`). It also has ESP32 firmware for the drive-bay and GPU fans. Default branch: `ILO-AMD`. License: PolyForm Shield 1.0.0 on `ILO-AMD` and the branches built from it. `ATX-AMD`, `ILO-CUDA`, `pre-mclk` and `temp` still say MIT.

## State

- `ILO-AMD` = `e75a67bea`, with PR 4 merged on 2026-12-24. `handoff` has the same code.
- PR 4 brings up the GPU fans with only one fan wired, plus firmware 1.5.0. 98 tests pass against a fake ESP32, and `HANDOFF.md` on `ILO-AMD` says one fan passed on a real board on the bench. **It has not been tested in the server.** It changes cooling, so do task 1 before you deploy it. To go back, use `7673be6e0`.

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
- Tests: `pytest tests`.
- Set the tokens in `.env`. If you set the power token, set it in Argos too, or its power calls get a 401.
- No IP addresses, server paths or tokens in this public repo.
- Keep the curve method. Do not replace it with fan targets.
- Never merge the three variants into each other.

## The live setup

- Do not deploy, restart or change live settings without the owner's OK. Tag the running image first, so there is a way back.
- The full notes with live paths are on the homelab NAS share, in `HomeLab/rocm` (start at `README.md`) and `HomeLab/handoff` (start at `START-HERE.md`). They are not here because they hold private details.
