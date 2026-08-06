#!/bin/sh
set -eu

: "${NOVNC_TOKEN_FILE:=/run/scrapper/novnc.tokens}"

umask 077
mkdir -p "$(dirname "$NOVNC_TOKEN_FILE")"
: > "$NOVNC_TOKEN_FILE"

Xvfb :99 -screen 0 1920x1080x24 -nolisten tcp > /tmp/xvfb.log 2>&1 &
openbox-session > /tmp/openbox.log 2>&1 &
x11vnc -display :99 -localhost -forever -shared -nopw -rfbport 5900 \
  > /tmp/x11vnc.log 2>&1 &
websockify --web=/usr/share/novnc --token-plugin=TokenFile \
  --token-source="$NOVNC_TOKEN_FILE" 0.0.0.0:6080 \
  > /tmp/websockify.log 2>&1 &

exec python -m uvicorn src.interaction_app:app --host 0.0.0.0 --port 5020
