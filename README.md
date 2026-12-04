# RCADP — Resilient Cloud Application Demonstration Platform

A control panel for injecting failures into a containerised nginx service (CPU starvation, memory exhaustion, disk exhaustion, network failure) and walking through graduated, step-by-step recovery workflows.

## Two ways to run it

| Mode | Where | What runs the failures |
|------|-------|------------------------|
| **Full platform** | A Linux host with Podman | Real `stress-ng`, `fallocate`, `iptables` and nginx inside the `rcadp-target` container |
| **Demo mode** | Vercel (or anywhere, with `RCADP_DEMO_MODE=1`) | An emulated `rcadp-target` (`control-panel/modules/demo.py`) that interprets the same commands. Each visitor gets a private sandbox stored in a cookie |

In both modes the simulation and recovery logic in `control-panel/modules/` is the same. Demo mode swaps only the lowest layer: `executor.run()` and the metrics readers.

## Deploy the demo to Vercel

1. Push this repo to GitHub.
2. In Vercel: **Add New → Project → Import** this repository. Leave **Root Directory** as the repo root; Vercel detects the FastAPI app in `app.py`.
3. Click **Deploy**. You don't need any environment variables, because demo mode switches on automatically on Vercel.

Or from the CLI:

```bash
npm i -g vercel
vercel          # preview deployment
vercel --prod   # production deployment
```

Deployment files: `app.py` (entrypoint), `requirements.txt`, `.python-version`, `vercel.json`, `.vercelignore`.

## Run the demo locally

```bash
pip install -r requirements.txt uvicorn
RCADP_DEMO_MODE=1 uvicorn app:app --reload
# http://localhost:8000
```

## Run the full platform (Linux + Podman)

```bash
./setup.sh    # build images and create the pod
./start.sh    # start rcadp-target (nginx) and rcadp-panel (FastAPI)
./stop.sh
```

- Control panel: http://localhost:8000
- Target app: http://localhost:8080
- API docs: http://localhost:8000/docs
