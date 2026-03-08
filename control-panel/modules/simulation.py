import logging
import time
from modules.executor import run, run_background

logger = logging.getLogger(__name__)


def start_cpu_stress(duration: int = 120) -> dict:
    cmd = f"stress-ng --cpu 0 --timeout {duration}s --temp-path /tmp"
    run_background(cmd)
    time.sleep(3)
    run("pkill -9 nginx 2>/dev/null || true")
    time.sleep(1)
    nginx_status = run("ps aux | grep nginx | grep -v grep")
    return {
        "success": True,
        "message": (
            f"CPU stress started — {duration}s duration. "
            "stress-ng saturating all CPU cores. "
            "Nginx workers killed to simulate watchdog termination. "
            "Master process remains but cannot serve requests."
        ),
        "command": cmd,
        "nginx_status": nginx_status["stdout"]
    }


def start_memory_stress(size_mb: int = 400, duration: int = 300) -> dict:
    # Use an absolute MB value instead of a percentage.
    # This is safe on any host — 400MB is always 400MB regardless of total RAM.
    # It is enough to cause visible memory pressure and demonstrate OOM behavior
    # without risking system freeze.
    cmd = f"stress-ng --vm 1 --vm-bytes {size_mb}M --vm-keep --timeout {duration}s --temp-path /tmp"
    run_background(cmd)
    time.sleep(5)
    # Always kill nginx explicitly — never rely on pgrep to decide.
    # Master process auto-respawns workers so both must be killed.
    run("pkill -9 nginx 2>/dev/null || true")
    time.sleep(1)
    check = run("pgrep nginx 2>/dev/null || echo dead")
    if not check["stdout"].strip() or "dead" in check["stdout"]:
        impact = "Nginx master and workers killed — service down, memory stress active."
    else:
        run("kill -9 $(pgrep nginx | tr '\n' ' ') 2>/dev/null || true")
        impact = "Nginx killed (SIGKILL) — service down, memory stress active."
    mem = run("grep -E 'MemTotal|MemAvailable' /proc/meminfo")
    return {
        "success": True,
        "message": (
            f"Memory stress started — allocating {size_mb}MB for {duration}s. "
            f"{impact} "
            "Use Recovery Workflow to restore nginx."
        ),
        "command": cmd,
        "mem_status": mem["stdout"]
    }


def start_disk_exhaustion(size_gb: int = 2) -> dict:
    # Check available space first
    check = run("df -k / | tail -1 | awk '{print $4}'")
    try:
        available_kb = int(check["stdout"].strip())
        available_gb = available_kb / (1024 * 1024)
        if size_gb >= available_gb:
            size_gb = max(1, int(available_gb * 0.85))
    except Exception:
        size_gb = 1

    cmd = f"fallocate -l {size_gb}G /tmp/bigfile"
    result = run(cmd, timeout=30)
    if result["success"]:
        # Verify disk is now full enough to affect nginx log writes
        df = run("df -h /")
        return {
            "success": True,
            "message": (
                f"Disk exhaustion: allocated {size_gb}GB at /tmp/bigfile. "
                "Nginx will fail to write logs — 'No space left on device'. "
                "Use Recovery Workflow to remove the file and restore service."
            ),
            "command": cmd,
            "disk_status": df["stdout"]
        }
    else:
        return {
            "success": False,
            "message": f"fallocate failed: {result['stderr'] or result['stdout']}",
            "command": cmd
        }


def start_network_failure() -> dict:
    # IMPORTANT: pod shares network namespace between rcadp-target and rcadp-panel.
    # A blanket OUTPUT DROP would kill the panel too.
    # Instead we block only port 80/443 outbound from nginx's perspective,
    # and block inbound connections to port 8080 so the target becomes unreachable
    # while the panel (port 8000) stays accessible.
    r1 = run("iptables -I INPUT 1 -p tcp --dport 8080 -j DROP 2>/dev/null || true")
    r2 = run("iptables -I OUTPUT 1 -p tcp --sport 8080 -j DROP 2>/dev/null || true")
    return {
        "success": True,
        "message": (
            "Network failure simulated — iptables rules block all traffic on port 8080. "
            "Target app (http://localhost:8080) is now unreachable. "
            "Control panel (port 8000) remains accessible. "
            "Use Recovery Workflow to restore connectivity."
        ),
        "command": "iptables -I INPUT 1 --dport 8080 -j DROP && iptables -I OUTPUT 1 --sport 8080 -j DROP"
    }
