#!/bin/bash
# start.sh
set -e
echo "=== Starting RCADP ==="
echo ""

echo "[1/2] Starting target container (Nginx)"
podman run -d \
    --pod rcadp-pod \
    --name rcadp-target \
    --privileged \
    --memory 512m \
    --memory-swap 512m \
    --cpuset-cpus=0-1 \
    --tmpfs /tmp:size=3g \
    rcadp-target-img
echo "      Target container started."
echo ""

echo "[2/2] Starting control panel container (FastAPI)"
podman run -d \
    --pod rcadp-pod \
    --name rcadp-panel \
    --privileged \
    --security-opt label=disable \
    -v /run/user/1000/podman/podman.sock:/run/podman/podman.sock \
    -v /sys/fs/cgroup:/sys/fs/cgroup:ro \
    -v /proc:/host/proc:ro \
    rcadp-panel-img
echo "      Control panel started."
echo ""

echo "=== RCADP is running ==="
echo ""
echo "  Control Panel : http://localhost:8000"
echo "  Target App    : http://localhost:8080"
echo "  API Docs      : http://localhost:8000/docs"
echo ""
echo "  Resource limits on rcadp-target:"
echo "    CPU    : 2 cores (hard limit via cgroup)"
    echo "    Memory : 512MB (hard limit, no swap)"
echo "    /tmp   : 3GB tmpfs (isolated from host disk)"
echo ""
echo "Run ./stop.sh to stop everything."
