#!/usr/bin/env bash
set -euo pipefail

image="scrapper-capture-test:local"

docker build --target capture-test -t "$image" .
docker run --rm \
  --read-only \
  --cap-drop ALL \
  --security-opt no-new-privileges \
  --security-opt "seccomp=$PWD/docker/chromium-seccomp.json" \
  --pids-limit 256 \
  --shm-size 2g \
  --tmpfs /tmp:rw,nosuid,nodev,size=512m,mode=1777 \
  --tmpfs /home/app/.cache:rw,nosuid,nodev,size=256m,uid=10001,gid=10001 \
  --tmpfs /home/app/.config:rw,nosuid,nodev,size=64m,uid=10001,gid=10001 \
  --tmpfs /home/app/.local:rw,nosuid,nodev,size=64m,uid=10001,gid=10001 \
  --volume "$PWD/tests:/app/tests:ro" \
  -e SCRAPPER_FINAL_IMAGE_TESTS=1 \
  "$image" \
  python -m pytest -p no:cacheprovider --no-cov -q \
    tests/integration/test_final_image_browser.py \
    tests/integration/test_final_image_dual_track.py
