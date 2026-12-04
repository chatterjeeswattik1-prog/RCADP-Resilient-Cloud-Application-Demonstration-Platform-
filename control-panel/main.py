import logging
import os
from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fastapi.responses import StreamingResponse, PlainTextResponse

from modules.metrics    import get_all_metrics
from modules.simulation import (
    start_cpu_stress, start_memory_stress,
    start_disk_exhaustion, start_network_failure
)
from modules.recovery import (
    diagnose_cpu, cpu_step1_renice,
    cpu_step2_kill_or_restart, cpu_step3_restore_or_terminate,
    cpu_restart_nginx, cpu_step2_kill_stress,
    diagnose_memory, memory_step1_free_cache,
    memory_step2_renice_consumer, memory_step3_kill_consumer,
    diagnose_disk, disk_step1_remove_fill_file,
    disk_step2_rotate_logs, disk_step3_emergency_cleanup,
    diagnose_network, network_step1_remove_drop_rule,
    network_step2_flush_rules, network_step3_restart_networking,
)
from modules.logs  import get_recent_logs, stream_nginx_log
from modules import demo, recovery, simulation
from modules.demo import DEMO_MODE
import asyncio
from modules.state import (
    get_state, set_simulation, set_recovery_step, get_recovery_state, clear_simulation
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)

app = FastAPI(title="RCADP Control Panel", version="3.0.0")


BASE_DIR = os.path.dirname(os.path.abspath(__file__))

if DEMO_MODE:
    # Emulated target: shorten the deliberate pauses between recovery commands
    demo.speed_up(recovery, simulation)


@app.on_event("startup")
async def start_background_tasks():
    # Serverless demo mode has no long-lived process; the check runs lazily
    # from /api/state instead.
    if not DEMO_MODE:
        asyncio.create_task(simulation_watchdog())


def check_simulation_still_running():
    """
    If the active simulation process is no longer running inside
    rcadp-target, clears the simulation state.
    """
    from modules.executor import run
    state = get_state()
    scenario = state.get("active_simulation")
    if not scenario:
        return
    if scenario in ("cpu", "memory"):
        result = run("pgrep stress-ng 2>/dev/null || true")
        still_running = bool(result["stdout"].strip())
    elif scenario == "disk":
        result = run("test -f /tmp/bigfile && echo yes || echo no")
        still_running = "yes" in result["stdout"]
    elif scenario == "network":
        result = run("iptables -L INPUT -n 2>/dev/null | grep DROP || true")
        still_running = bool(result["stdout"].strip())
    else:
        still_running = False
    if not still_running:
        clear_simulation()
        logging.getLogger(__name__).info(
            "Watchdog: cleared stale simulation state for scenario '%s'", scenario
        )


async def simulation_watchdog():
    """Polls every 10 seconds and clears stale simulation state."""
    while True:
        await asyncio.sleep(10)
        try:
            check_simulation_still_running()
        except Exception as e:
            logging.getLogger(__name__).warning("Watchdog error: %s", e)


@app.middleware("http")
async def demo_session(request: Request, call_next):
    """In demo mode, each visitor's sandbox travels in a cookie."""
    if not DEMO_MODE:
        return await call_next(request)
    session = demo.load_session(request.cookies.get(demo.COOKIE_NAME))
    token = demo.bind(session)
    try:
        response = await call_next(request)
    finally:
        demo.unbind(token)
    if session.dirty:
        response.set_cookie(
            demo.COOKIE_NAME, demo.dump_session(session),
            max_age=demo.COOKIE_MAX_AGE, httponly=True, samesite="lax",
            secure=request.headers.get("x-forwarded-proto", request.url.scheme) == "https",
        )
    return response


app.mount("/static", StaticFiles(directory=os.path.join(BASE_DIR, "static")), name="static")
templates = Jinja2Templates(directory=os.path.join(BASE_DIR, "templates"))
templates.env.globals["demo_mode"] = DEMO_MODE


def target_url(request: Request) -> str:
    """Where the browser can reach the target application."""
    if DEMO_MODE:
        return "/target/"
    configured = os.environ.get("RCADP_TARGET_URL")
    if configured:
        return configured
    return f"{request.url.scheme}://{request.url.hostname}:8080/"


templates.env.globals["target_url"] = target_url

REPO_URL = os.environ.get(
    "RCADP_REPO_URL",
    "https://github.com/chatterjeeswattik1-prog/RCADP-Resilient-Cloud-Application-Demonstration-Platform-.git",
)
templates.env.globals["repo_url"] = REPO_URL
templates.env.globals["repo_dir"] = REPO_URL.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")
templates.env.globals["app_version"] = app.version


# ── Pages ─────────────────────────────────────────────────────────────────

@app.get("/")
async def page_dashboard(request: Request):
    return templates.TemplateResponse("dashboard.html", {"request": request})

@app.get("/logs")
async def page_logs(request: Request):
    return templates.TemplateResponse("logs.html", {"request": request})

@app.get("/target/")
async def page_target(request: Request):
    """
    Demo mode only: the emulated rcadp-target. Mirrors what a real client
    would get from nginx on :8080 given the sandbox's current state.
    """
    if not DEMO_MODE:
        from fastapi.responses import RedirectResponse
        return RedirectResponse(target_url(request))
    status = demo.target_status()
    name = "target.html" if status["up"] else "target_down.html"
    return templates.TemplateResponse(name, {"request": request, "status": status},
                                      status_code=status["code"])

@app.get("/target/health")
async def page_target_health():
    if not DEMO_MODE:
        return PlainTextResponse("Not available outside demo mode\n", status_code=404)
    status = demo.target_status()
    return PlainTextResponse("OK\n" if status["up"] else status["reason"] + "\n",
                             status_code=status["code"])

@app.get("/recovery/{scenario}")
async def page_recovery(request: Request, scenario: str):
    return templates.TemplateResponse("recovery.html", {
        "request": request, "scenario": scenario
    })


# ── Metrics & State ───────────────────────────────────────────────────────

@app.get("/api/metrics")
async def api_metrics():
    return get_all_metrics()

@app.get("/api/state")
async def api_state():
    if DEMO_MODE:
        check_simulation_still_running()
    return get_state()


@app.post("/api/demo/reset")
async def api_demo_reset():
    """Demo mode only: discard this visitor's sandbox and start fresh."""
    if not DEMO_MODE:
        return {"success": False, "message": "Not running in demo mode."}
    demo.reset_session()
    return {"success": True, "message": "Sandbox reset."}

@app.get("/api/target")
async def api_target(request: Request):
    """Reachability of the target application, as seen from inside the pod."""
    if DEMO_MODE:
        status = demo.target_status()
    else:
        from modules.executor import run
        r = run("curl -s -o /dev/null -w '%{http_code}' --max-time 3 "
                "http://localhost:8080/health 2>/dev/null || echo unreachable")
        up = r["stdout"].strip() == "200"
        status = {"up": up, "code": 200 if up else None,
                  "reason": "OK" if up else "Unreachable",
                  "detail": "nginx is serving requests." if up
                            else f"Health check returned: {r['stdout'] or r['stderr'] or 'no response'}"}
    status["url"] = target_url(request)
    return status

@app.get("/api/recovery-state/{scenario}")
async def api_recovery_state(scenario: str):
    return get_recovery_state(scenario)


# ── Simulation ────────────────────────────────────────────────────────────

@app.post("/api/simulate/cpu")
async def api_simulate_cpu(duration: int = 120):
    result = start_cpu_stress(duration)
    if result["success"]:
        set_simulation("cpu", result["message"])
    return result

@app.post("/api/simulate/memory")
async def api_simulate_memory(size_mb: int = 400, duration: int = 300):
    result = start_memory_stress(size_mb, duration)
    if result["success"]:
        set_simulation("memory", result["message"])
    return result

@app.post("/api/simulate/disk")
async def api_simulate_disk(size_gb: int = 2):
    result = start_disk_exhaustion(size_gb)
    if result["success"]:
        set_simulation("disk", result["message"])
    return result

@app.post("/api/simulate/network")
async def api_simulate_network():
    result = start_network_failure()
    if result["success"]:
        set_simulation("network", result["message"])
    return result


# ── Recovery: CPU ─────────────────────────────────────────────────────────

def _rec(scenario, step, fn):
    result = fn()
    set_recovery_step(scenario, step, result)
    return result

@app.post("/api/recovery/cpu/diagnose")
async def api_cpu_diagnose():
    return _rec("cpu", "diagnose", diagnose_cpu)

@app.post("/api/recovery/cpu/step1")
async def api_cpu_step1():
    return _rec("cpu", "step1", cpu_step1_renice)

@app.post("/api/recovery/cpu/step2")
async def api_cpu_step2():
    return _rec("cpu", "step2", cpu_step2_kill_or_restart)

@app.post("/api/recovery/cpu/step2-kill")
async def api_cpu_step2_kill():
    result = _rec("cpu", "step2", cpu_step2_kill_stress)
    if result.get("success"):
        clear_simulation()
    return result

@app.post("/api/recovery/cpu/step3")
async def api_cpu_step3():
    result = _rec("cpu", "step3", cpu_step3_restore_or_terminate)
    if result.get("success"):
        clear_simulation()
    return result

@app.post("/api/recovery/cpu/restart")
async def api_cpu_restart():
    result = cpu_restart_nginx()
    if result.get("success"):
        clear_simulation()
    return result


# ── Recovery: Memory ──────────────────────────────────────────────────────

@app.post("/api/recovery/memory/diagnose")
async def api_memory_diagnose():
    return _rec("memory", "diagnose", diagnose_memory)

@app.post("/api/recovery/memory/step1")
async def api_memory_step1():
    return _rec("memory", "step1", memory_step1_free_cache)

@app.post("/api/recovery/memory/step2")
async def api_memory_step2():
    return _rec("memory", "step2", memory_step2_renice_consumer)

@app.post("/api/recovery/memory/step3")
async def api_memory_step3():
    result = _rec("memory", "step3", memory_step3_kill_consumer)
    if result.get("success"):
        clear_simulation()
    return result


# ── Recovery: Disk ────────────────────────────────────────────────────────

@app.post("/api/recovery/disk/diagnose")
async def api_disk_diagnose():
    return _rec("disk", "diagnose", diagnose_disk)

@app.post("/api/recovery/disk/step1")
async def api_disk_step1():
    return _rec("disk", "step1", disk_step1_remove_fill_file)

@app.post("/api/recovery/disk/step2")
async def api_disk_step2():
    return _rec("disk", "step2", disk_step2_rotate_logs)

@app.post("/api/recovery/disk/step3")
async def api_disk_step3():
    result = _rec("disk", "step3", disk_step3_emergency_cleanup)
    if result.get("success"):
        clear_simulation()
    return result


# ── Recovery: Network ─────────────────────────────────────────────────────

@app.post("/api/recovery/network/diagnose")
async def api_network_diagnose():
    return _rec("network", "diagnose", diagnose_network)

@app.post("/api/recovery/network/step1")
async def api_network_step1():
    return _rec("network", "step1", network_step1_remove_drop_rule)

@app.post("/api/recovery/network/step2")
async def api_network_step2():
    return _rec("network", "step2", network_step2_flush_rules)

@app.post("/api/recovery/network/step3")
async def api_network_step3():
    result = _rec("network", "step3", network_step3_restart_networking)
    if result.get("success"):
        clear_simulation()
    return result


# ── Logs ──────────────────────────────────────────────────────────────────

@app.get("/api/logs")
async def api_logs(lines: int = 50):
    return get_recent_logs(lines)

@app.get("/api/logs/stream")
async def api_logs_stream():
    session = demo.current_session()
    def generator():
        for chunk in stream_nginx_log(session):
            yield chunk
    return StreamingResponse(generator(), media_type="text/event-stream")
