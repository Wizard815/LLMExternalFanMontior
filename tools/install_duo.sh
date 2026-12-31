#!/bin/sh
# Install fan-bridge with the two-fan ESP32 controller on the server: back up,
# build, flash the ESP32 over USB, start, set up. Run it from the repo folder,
# with the GPUs idle: the ESP32 is plugged into this server.
#   sh tools/install_duo.sh [/dev/serial/by-id/usb-...]
#   FLASH=0 sh tools/install_duo.sh      # ESP32 already has this firmware
set -eu
cd "$(dirname "$0")/.."

die() { echo "$*" >&2; exit 1; }

[ -f secrets/ilo_creds.json ] || die "secrets/ilo_creds.json is missing (see ilo_creds.json.example)."
docker compose config | grep -q 'ILO_HOST.*CHANGE_ME' && die "Set ILO_HOST (docker-compose.yml or your override) first."

port="${1:-}"
if [ -z "$port" ]; then
  set -- /dev/serial/by-id/*
  [ -e "$1" ] || die "No USB serial port. Plug the ESP32 into this server."
  [ "$#" -eq 1 ] || die "More than one USB serial port; give the ESP32's: $*"
  port="$1"
fi
dev="$(readlink -f "$port")"
[ -c "$dev" ] || die "$port is not a serial port."

stamp="$(date +%Y%m%d-%H%M%S)"
if docker image inspect fan-bridge:latest >/dev/null 2>&1; then
  docker tag fan-bridge:latest "fan-bridge:before-duo-$stamp"
  echo "Old image kept as fan-bridge:before-duo-$stamp"
fi
if [ -f data/settings.json ]; then
  cp data/settings.json "data/settings.json.before-duo-$stamp"
  echo "Settings kept as data/settings.json.before-duo-$stamp"
fi

docker compose build fan-bridge

if [ "${FLASH:-1}" = "1" ]; then
  # fan-bridge must let go of the port. iLO keeps its last fan minimum meanwhile.
  docker compose stop fan-bridge
  docker run --rm --device "$dev:$dev" --entrypoint python3 fan-bridge:latest \
    -m esptool --chip esp32 --port "$dev" --baud 460800 \
    write-flash 0x0 /app/firmware/mi50_duo.bin \
    || { docker compose up -d; die "Flashing failed. fan-bridge is running again; hold the ESP32's BOOT button and retry."; }
fi

docker compose up -d
echo "Waiting for fan-bridge..."
i=0
until docker compose exec -T fan-bridge python3 -c \
  "import urllib.request as u; u.urlopen('http://127.0.0.1:5000/api/state', timeout=3)" 2>/dev/null; do
  i=$((i + 1))
  [ "$i" -lt 30 ] || die "fan-bridge did not come up: docker compose logs fan-bridge"
  sleep 2
done

# The same port as the container sees it (the host's /dev is /hostdev there).
docker compose exec -T fan-bridge python3 /app/tools/setup_duo.py --port "/hostdev/${port#/dev/}"
echo "Done. Dashboard: port 5000. Check that it shows fan 1's rpm and fan 2 on or off."
