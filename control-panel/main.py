import logging
from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fastapi.responses import StreamingResponse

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
import asyncio
from modules.state import (
    get_state, set_simulation, set_recovery_step, get_recovery_state, clear_simulation
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)

app = FastAPI(title="RCADP Control Panel", version="3.0.0")


@app.on_event("startup")
async def start_background_tasks():
    asyncio.create_task(simulation_watchdog())


async def simulation_watchdog():
    """
    Polls every 10 seconds. If the active simulation process is no longer
    running inside rcadp-target, clears the simulation state automatically.
    """
    from modules.executor import run
    from modules.state import get_state, clear_simulation
    PROCESS_MAP = {
        "cpu":     "stress-ng",
        "memory":  "stress-ng",
        "disk":    "bigfile",
        "network": "iptables",
    }
    while True:
        await asyncio.sleep(10)
        try:
            state = get_state()
            scenario = state.get("active_simulation")
            if not scenario:
                continue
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
        except Exception as e:
            logging.getLogger(__name__).warning("Watchdog error: %s", e)
app.mount("/static", StaticFiles(directory="static"), name="static")
templates = Jinja2Templates(directory="templates")


# ── Pages ─────────────────────────────────────────────────────────────────

@app.get("/")
async def page_dashboard(request: Request):
    return templates.TemplateResponse("dashboard.html", {"request": request})

@app.get("/logs")
async def page_logs(request: Request):
    return templates.TemplateResponse("logs.html", {"request": request})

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
    return get_state()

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
    def generator():
        for chunk in stream_nginx_log():
            yield chunk
    return StreamingResponse(generator(), media_type="text/event-stream")
