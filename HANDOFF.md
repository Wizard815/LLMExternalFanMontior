# HANDOFF: LLMExternalFanMontior (fan-bridge, was ilofanmonitorgpu)

State on 2026-12-24.

## What this is

Drives server fans from MI50 temperatures, and gives Argos an API for GPU power caps (`/api/power`). It also has ESP32 firmware for the drive-bay and GPU fans. Default branch: `ILO-AMD`. License: PolyForm Shield 1.0.0.

## State

- `ILO-AMD` = `7673be6e0`. `handoff` = `ILO-AMD` + this file.
- **PR 4 is open and not merged**: brings up the GPU fans with only one fan wired, plus firmware 1.5.0. 98 tests pass against a fake ESP32. **It has not been run on a real board**, and it changes cooling behaviour, so bench-test it first.

## Branches

| Branch | What |
|---|---|
| `ILO-AMD` | HPE iLO server with AMD cards, the main line |
| `ATX-AMD` | Same tool for an ATX PC. A separate live variant, do not merge it into ILO-AMD |
| `ILO-CUDA` | NVIDIA variant |
| `claude/project-thread-laggr6` | PR 4 |
| `claude/project-thread-c502cl` | One small test fix (fake ESP32 pty in raw mode), unmerged and safe to take |
| `pre-mclk`, `temp`, `local/heat-ease` | Old snapshots |

## Next tasks, in order

1. PR 4: run `tools/gpufans_test.py` over USB and follow `docs/gpu-fans/ONE-FAN.md` on that branch. Merge only after the bench test passes and someone is there to watch temperatures.
2. When the second fan arrives, change `gpu_fans_fitted` as that document says.
3. Confirm power caps really apply on the cards. The `/gpu/cardN` mounts must be writable, otherwise the Argos caps do nothing.
4. Port fixes both variants need from `ILO-AMD` to `ATX-AMD` by hand.

## Traps

- Fans are the only cooling for the cards and disks. Never leave fan control stopped, and keep the failsafe working.
- Tests: `pytest tests`.
- Set the tokens in `.env`. If you set the power token, set it in Argos too, or its power calls get a 401.
- No IP addresses, server paths or tokens in this public repo.
