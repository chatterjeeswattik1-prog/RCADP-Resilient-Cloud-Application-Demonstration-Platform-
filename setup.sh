#!/bin/bash
# setup.sh
#
# This script builds both container images and creates the Podman Pod.
# Run this ONCE before starting the project.
#
# What is a Podman Pod?
# A pod groups containers so they share one network namespace.
# Both containers will be able to reach each other using localhost.
# Port 8000 (control panel) and port 80 (nginx) are exposed from the Pod.

set -e  # Exit immediately if any command fails

echo "=== RCADP Setup ==="
echo ""

# ── Step 1: Create the Pod ─────────────────────────────────────────────────
# --name        : Name of the Pod
# -p 8000:8000  : Map host port 8000 to Pod port 8000 (control panel)
# -p 8080:80    : Map host port 8080 to Pod port 80   (nginx target)
echo "[1/3] Creating Podman Pod: rcadp-pod"
podman pod create \
    --name rcadp-pod \
    --userns=keep-id \
    -p 8000:8000 \
    -p 8080:8080

echo "      Pod created."
echo ""

# ── Step 2: Build the target application image ────────────────────────────
echo "[2/3] Building target application image (rcadp-target-img)"
podman build -t rcadp-target-img ./target-app/
echo "      Target image built."
echo ""

# ── Step 3: Build the control panel image ────────────────────────────────
echo "[3/3] Building control panel image (rcadp-panel-img)"
podman build -t rcadp-panel-img ./control-panel/
echo "      Control panel image built."
echo ""

echo "=== Setup complete ==="
echo ""
echo "Next step: run ./start.sh to start the application."
