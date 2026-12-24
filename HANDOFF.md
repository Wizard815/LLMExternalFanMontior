# Handoff: LLMExternalFanMontior

For any model or person picking this repo up without the earlier chats. Written 2026-12-24. Code and docs in this repo win over this page when they differ.

Fan control for the servers and the GPU fans.

## Read first
- **Read the longer notes too:** this repo's branch `handoff` has its own `HANDOFF.md` with branches, build steps and ordered tasks.
- `README.md`, `docs/`; PR 4 adds `docs/gpu-fans/ONE-FAN.md`.
- Handoff share: `threads/mi50-fan-demo.md`, `memory/servers-and-fans.md`.

## Where things stand
- Three separate branches: `ILO-AMD` (default), `ATX-AMD`, `ILO-CUDA`.
- PR 4: firmware 1.5.0 for the ESP32 GPU fans. One fan passed on a real board on the bench (newer than what the branch note says).

## Next steps
- After Wizard fits the fan: test the fan following the card's temperature, then pull the USB lead and check it goes to 100%.
- Then merge PR 4.

## Build and check
- The tests named in `README.md`; the firmware has its own build notes.

## Don't
- Don't merge the three branches into each other. Port changes by hand.
- Don't replace the curve method with fan targets.
- Don't put addresses, hostnames, logins, people's names or keys in this repo. Secrets live in environment files on the servers; docs name the variable only.
- Don't deploy, restart or change live settings without Wizard's OK. Tag the running image first so there is a way back.

## The rest of the notes
The full handoff (all systems, live paths, per-topic notes, project memory) is on the homelab NAS share: `HomeLab/handoff/START-HERE.md`. It isn't in this repo because it holds private details.
