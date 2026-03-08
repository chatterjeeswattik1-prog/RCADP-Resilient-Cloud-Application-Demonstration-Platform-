#!/bin/bash
# stop.sh
#
# Stops and removes all containers and the Pod.
# The images remain - you do not need to rebuild them.
# Run setup.sh + start.sh again to restart from scratch.

echo "=== Stopping RCADP ==="
echo ""

echo "[1/3] Stopping containers"
podman stop rcadp-panel  2>/dev/null || echo "      rcadp-panel was not running"
podman stop rcadp-target 2>/dev/null || echo "      rcadp-target was not running"

echo "[2/3] Removing containers"
podman rm rcadp-panel  2>/dev/null || true
podman rm rcadp-target 2>/dev/null || true

echo "[3/3] Removing Pod"
podman pod rm rcadp-pod 2>/dev/null || echo "      Pod was not found"

echo ""
echo "=== Stopped. Images are preserved. ==="
echo "Run ./setup.sh and then ./start.sh to restart."
