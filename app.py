"""
Vercel entrypoint.

Vercel auto-detects a FastAPI `app` in a root-level app.py. The real
application lives in control-panel/main.py; this shim puts that folder on the
import path and enables demo mode, which replaces the Podman-backed target
container with a per-visitor emulation (see control-panel/modules/demo.py).
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "control-panel"))
os.environ.setdefault("RCADP_DEMO_MODE", "1")

from main import app as _app  # noqa: E402

app = _app
