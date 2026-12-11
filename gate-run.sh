#!/bin/sh
# 2026-12-04 (codebox): one container. A Docker gate runs next to the app and
# holds the socket, replacing the separate docker-socket-proxy container.
# If either the gate or the app stops, the container exits and Docker restarts both.
"$@" &
APP=$!
$GATE_CMD &
GATE=$!
trap "kill -TERM $APP $GATE 2>/dev/null" TERM INT
while kill -0 $APP 2>/dev/null && kill -0 $GATE 2>/dev/null; do sleep 2; done
kill -TERM $APP $GATE 2>/dev/null; wait
exit 1
