#!/bin/bash
# Deploy ATX-AMD on codebox and check it (2026-12-11).
#   sudo tools/codebox-deploy.sh                 deploy + checks
#   sudo tools/codebox-deploy.sh /path/model.gguf   ... then a 2-minute llama-bench load test
# Run from /data/apps/fan-monitor. Touches only the fan-monitor container.
set -u
cd /data/apps/fan-monitor || exit 1
GPU=/sys/bus/pci/devices/0000:03:00.0
HW=$(ls -d $GPU/hwmon/hwmon* | head -1)
CHIP=/sys/devices/platform/nct6687.2592/hwmon/$(ls /sys/devices/platform/nct6687.2592/hwmon/ | head -1)
API=http://127.0.0.1:5000
ok() { echo "  OK   $*"; }
bad() { echo "  FAIL $*"; FAILS=$((${FAILS:-0}+1)); }

echo "== GPU idle?"
VRAM=$(( $(cat $GPU/mem_info_vram_used) / 1048576 )); BUSY=$(cat $GPU/gpu_busy_percent)
echo "  VRAM ${VRAM} MiB, busy ${BUSY}%"
if [ "$VRAM" -gt 512 ] || [ "$BUSY" -gt 5 ]; then
  echo "  The MI50 is in use (llama-rocm / argos-node?). Run again once it is idle."; exit 1
fi
CAP_BEFORE=$(( $(cat $HW/power1_cap) / 1000000 ))
echo "  power cap before: ${CAP_BEFORE} W"

echo "== Update and rebuild"
git fetch origin ATX-AMD && git merge --ff-only origin/ATX-AMD || exit 1
[ -x gate/auto ] || { echo "gate/auto missing (A.U.T.O binary, not in git)"; exit 1; }
docker compose build >build.log 2>&1 || { tail -20 build.log; exit 1; }
docker compose up -d || exit 1

echo "== Wait for the dashboard"
for i in $(seq 1 30); do curl -fs $API/api/state >/dev/null && break; sleep 2; done
curl -fs -X POST $API/api/settings -H 'Content-Type: application/json' -d '{"perf_control": true}' >/dev/null \
  && ok "perf on demand switched on" || bad "could not switch perf on demand on"
sleep 5

echo "== Checks"
[ "$(cat $CHIP/pwm3_enable)" = 1 ] && ok "blower ch3 manual (owned), duty $(( $(cat $CHIP/pwm3) * 100 / 255 ))%" || bad "pwm3_enable=$(cat $CHIP/pwm3_enable)"
for c in 4 6; do echo "  ch$c pwm${c}_enable=$(cat $CHIP/pwm${c}_enable) (2 = board; 1 only while fan-monitor raises it)"; done
curl -fs $API/api/power | python3 -c '
import json,sys; d=json.load(sys.stdin); c=[x for x in d["cards"] if x["pci"]=="0000:03:00.0"]
print("  OK   /api/power lists 0000:03:00.0, cap %s W, perf %s" % (c[0]["cap_w"], c[0]["perf_level"]) if c else "  FAIL /api/power: no 0000:03:00.0: " + json.dumps(d)[:300])'
CAP_NOW=$(( $(cat $HW/power1_cap) / 1000000 ))
[ "$CAP_NOW" = "$CAP_BEFORE" ] && ok "cap unchanged after restart (${CAP_NOW} W)" || bad "cap was ${CAP_BEFORE} W, now ${CAP_NOW} W"
echo "  perf level now: $(cat $GPU/power_dpm_force_performance_level) (high for perf_idle_sec after start, then auto)"
docker logs --tail 15 fan-monitor 2>&1 | sed 's/^/  log: /'

MODEL=${1:-}
if [ -n "$MODEL" ]; then
  echo "== Load test (llama-bench, ~2 min): watch junction, blower and perf level"
  docker run --rm -d --name fan-loadtest --device /dev/kfd --device /dev/dri --group-add 44 --group-add 991 --entrypoint /app/llama-bench \
    -v /data/llmbin:/data/llmbin -v "$(dirname "$MODEL")":/m:ro mx-llamacpp-codebox:5ff08ab \
    -m "/m/$(basename "$MODEL")" -p 2048 -n 512 -r 3 >/dev/null || exit 1
  MAXJ=0
  for i in $(seq 1 60); do
    J=$(curl -fs $API/api/state | python3 -c 'import json,sys; s=json.load(sys.stdin)["state"]; g=(s["gpus"] or [{}])[0]; print("%.0f %s %s %s" % (g.get("junction_c") or 0, s["floor_pct"], s["phase"], s.get("perf_mode")))')
    set -- $J; [ "$1" -gt "$MAXJ" ] && MAXJ=$1
    echo "  t=$((i*2))s junction $1 C, floor $2%, phase $3, perf $4, blower $(( $(cat $CHIP/pwm3) * 100 / 255 ))% $(cat $CHIP/fan3_input) rpm, level $(cat $GPU/power_dpm_force_performance_level)"
    docker ps -q -f name=fan-loadtest | grep -q . || break
    sleep 2
  done
  docker stop fan-loadtest >/dev/null 2>&1
  [ "$MAXJ" -le 90 ] && ok "max junction ${MAXJ} C" || bad "max junction ${MAXJ} C (over 90)"
fi
echo "== Done, ${FAILS:-0} failed"
