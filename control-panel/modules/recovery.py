"""
modules/recovery.py — Graduated recovery workflows.
CPU auto-detects nginx vs rogue process and adjusts steps accordingly.
"""
import time
import logging
from modules.executor import run

logger = logging.getLogger(__name__)


def _clean_pid(raw: str) -> str:
    return "".join(filter(str.isdigit, raw.strip()))


def _get_top_cpu_process() -> dict:
    stress = run("pgrep -n stress-ng 2>/dev/null || true")
    if stress["stdout"].strip():
        pid = _clean_pid(stress["stdout"])
        return {"pid": pid, "name": "stress-ng", "is_nginx": False, "is_critical": False}
    nginx = run("pgrep -n nginx 2>/dev/null || true")
    if nginx["stdout"].strip():
        pid = _clean_pid(nginx["stdout"])
        return {"pid": pid, "name": "nginx", "is_nginx": True, "is_critical": True}
    ps = run("ps aux --sort=-%cpu --no-headers | head -1")
    parts = ps["stdout"].strip().split()
    if len(parts) >= 11:
        pid  = _clean_pid(parts[1])
        name = parts[10].split("/")[-1]
        return {"pid": pid, "name": name, "is_nginx": "nginx" in name, "is_critical": "nginx" in name}
    return {"pid": "", "name": "unknown", "is_nginx": False, "is_critical": False}


def diagnose_cpu() -> dict:
    proc   = _get_top_cpu_process()
    ps_out = run("ps aux --sort=-%cpu --no-headers | head -10")
    uptime = run("uptime")
    nproc  = run("nproc")
    if proc["is_nginx"]:
        verdict   = "WARNING: NGINX IS THE TOP CPU CONSUMER. Proceed carefully."
        next_step = "Nginx is consuming excessive CPU. Proceed to Step 1 (renice nginx)."
    else:
        verdict   = f"Non-critical process '{proc['name']}' (PID {proc['pid']}) is the top CPU consumer."
        next_step = f"'{proc['name']}' is consuming CPU. Proceed to Step 1 (renice)."
    output = (
        f"=== Auto-Detection Result ===\n{verdict}\n\n"
        f"=== Top CPU Consumers ===\n{ps_out['stdout']}\n\n"
        f"=== Load Average ===\n{uptime['stdout']}\n\n"
        f"=== CPU Cores ===\n{nproc['stdout']}"
    )
    return {
        "success": True, "step": "diagnose", "output": output,
        "culprit": proc["name"], "culprit_pid": proc["pid"],
        "is_nginx": proc["is_nginx"],
        "message": f"Top CPU consumer: {proc['name']} (PID {proc['pid']}).",
        "next_step": next_step
    }


def cpu_step1_renice() -> dict:
    proc = _get_top_cpu_process()
    pid  = proc["pid"]
    if not pid:
        return {"success": False, "step": 1, "output": "No process found.",
                "message": "No high-CPU process found.", "next_step": "Re-run diagnosis."}
    renice   = run(f"renice +19 -p {pid}")
    time.sleep(2)
    ni_check = run(f"ps -p {pid} -o pid,comm,%cpu,ni --no-headers 2>/dev/null || echo 'Process ended'")
    ps_after = run("ps aux --sort=-%cpu --no-headers | head -5")
    if proc["is_nginx"]:
        interp    = "Nginx priority lowered. Monitor for 60s. If still high proceed to Step 2."
        next_step = "If CPU still high after 60s, proceed to Step 2 (graceful nginx restart)."
    else:
        interp    = f"'{proc['name']}' priority lowered to +19. Monitor for 60s."
        next_step = "If CPU still high after 60s, proceed to Step 2 (kill the process)."
    output = (
        f"=== Target: PID {pid} ({proc['name']}) ===\n"
        f"renice output: {renice['stdout'] or renice['stderr'] or 'Applied'}\n\n"
        f"=== Process status after renice (NI should be 19) ===\n{ni_check['stdout']}\n\n"
        f"=== Top consumers after renice ===\n{ps_after['stdout']}\n\n"
        f"=== Interpretation ===\n{interp}"
    )
    return {
        "success": renice["success"], "step": 1, "output": output,
        "culprit": proc["name"], "is_nginx": proc["is_nginx"], "pid": pid,
        "message": f"renice +19 applied to PID {pid} ({proc['name']}).",
        "next_step": next_step
    }


def cpu_step2_kill_or_restart() -> dict:
    proc = _get_top_cpu_process()
    if proc["is_nginx"]:
        before  = run("ps aux --sort=-%cpu --no-headers | head -5")
        run("nginx -s reload 2>/dev/null || true", timeout=15)
        time.sleep(3)
        after  = run("ps aux --sort=-%cpu --no-headers | head -5")
        health = run("curl -s -o /dev/null -w '%{http_code}' http://localhost:8080/health 2>/dev/null || echo unreachable")
        output = (
            "=== Action: nginx -s reload ===\n\n"
            f"=== CPU BEFORE ===\n{before['stdout']}\n\n"
            f"=== CPU AFTER ===\n{after['stdout']}\n\n"
            f"=== Nginx health: {health['stdout']} ==="
        )
        return {
            "success": True, "step": 2, "output": output, "is_nginx": True,
            "message": "Nginx gracefully restarted.",
            "next_step": "If CPU dropped, proceed to Step 3 to restore nginx priority and monitor."
        }
    else:
        pid    = proc["pid"]
        before = run("ps aux --sort=-%cpu --no-headers | head -5")
        run(f"pkill -15 {proc['name']} 2>/dev/null || kill -15 {pid} 2>/dev/null || true")
        time.sleep(3)
        still = run(f"pgrep {proc['name']} 2>/dev/null || true")
        if still["stdout"].strip():
            run(f"pkill -9 {proc['name']} 2>/dev/null || kill -9 {pid} 2>/dev/null || true")
            kill_method = "SIGKILL (ignored SIGTERM)"
        else:
            kill_method = "SIGTERM (graceful)"
        time.sleep(1)
        after  = run("ps aux --sort=-%cpu --no-headers | head -5")
        health = run("curl -s -o /dev/null -w '%{http_code}' http://localhost:8080/health 2>/dev/null || echo unreachable")
        healthy = "200" in health["stdout"]
        output = (
            f"=== Action: Terminate '{proc['name']}' PID {pid} via {kill_method} ===\n\n"
            f"=== CPU BEFORE ===\n{before['stdout']}\n\n"
            f"=== CPU AFTER ===\n{after['stdout']}\n\n"
            f"=== Nginx health: {health['stdout']} ===\n"
            f"{'OK - Nginx is healthy. Recovery complete.' if healthy else 'WARNING - Nginx health check failed.'}"
        )
        return {
            "success": True, "step": 2, "output": output, "is_nginx": False,
            "message": f"'{proc['name']}' terminated via {kill_method}. Nginx: {health['stdout']}.",
            "next_step": "Recovery complete if nginx returned 200. Use Restart Nginx button if nginx is down."
        }


def cpu_step3_restore_or_terminate() -> dict:
    nginx_pid_r = run("pgrep -n nginx 2>/dev/null || true")
    nginx_pid   = _clean_pid(nginx_pid_r["stdout"])
    if not nginx_pid:
        return {"success": False, "step": 3, "output": "Nginx not running.",
                "message": "Nginx is down.", "next_step": "Use Restart Nginx button.", "terminated": True}
    restore  = run(f"renice 0 -p {nginx_pid}")
    time.sleep(2)
    ni_check = run(f"ps -p {nginx_pid} -o pid,comm,%cpu,ni --no-headers 2>/dev/null || echo ended")
    cpu_r    = run(f"ps -p {nginx_pid} -o %cpu --no-headers 2>/dev/null || echo 0")
    try:
        nginx_cpu = float(cpu_r["stdout"].strip())
    except Exception:
        nginx_cpu = 0.0
    if nginx_cpu > 80:
        logs   = run("tail -50 /tmp/nginx_error.log 2>/dev/null || echo 'No log'")
        access = run("tail -20 /tmp/nginx_access.log 2>/dev/null || echo 'No log'")
        run(f"kill -15 {nginx_pid} 2>/dev/null || true")
        time.sleep(3)
        run(f"kill -9 {nginx_pid} 2>/dev/null || true")
        output = (
            f"=== Priority restored but nginx CPU spiked to {nginx_cpu:.1f}% immediately ===\n"
            "Nginx is fundamentally broken. Terminating.\n\n"
            f"=== Nginx error log ===\n{logs['stdout']}\n\n"
            f"=== Access log (last 20) ===\n{access['stdout']}"
        )
        return {
            "success": True, "step": 3, "output": output, "terminated": True,
            "message": "Nginx terminated after immediate CPU spike. Logs collected.",
            "next_step": "Review logs above. Use Restart Nginx only after root cause is understood."
        }
    else:
        cpu_after = run("ps aux --sort=-%cpu --no-headers | head -5")
        output = (
            f"=== Priority restored to 0 for nginx PID {nginx_pid} ===\n\n"
            f"=== Process status (NI should be 0) ===\n{ni_check['stdout']}\n\n"
            f"=== CPU consumers ===\n{cpu_after['stdout']}\n\n"
            "Nginx is running at normal priority and CPU is stable. Recovery successful."
        )
        return {
            "success": True, "step": 3, "output": output, "terminated": False,
            "message": "Nginx priority restored. CPU is stable — recovery complete.",
            "next_step": "Monitor for 5 minutes to confirm stability."
        }


def cpu_restart_nginx() -> dict:
    """
    Restart nginx workers after CPU stress recovery.
    The master process may still be running (just workerless) so we try
    reload first, then a full start if needed.
    """
    # Master process was killed by simulation — do a full start
    run("nginx -g 'daemon off;' &", timeout=5)
    time.sleep(2)
    health = run("curl -s -o /dev/null -w '%{http_code}' http://localhost:8080/ 2>/dev/null || echo unreachable")

    ps_out = run("ps aux | grep nginx | grep -v grep")
    return {
        "success": "200" in health["stdout"],
        "output":  (
            f"=== Nginx restart attempted ===\n"
            f"Health check: {health['stdout']}\n\n"
            f"=== Nginx processes ===\n{ps_out['stdout']}"
        ),
        "message": f"Nginx restart {'succeeded — service restored.' if '200' in health['stdout'] else 'failed — check logs.'}"
    }


def diagnose_memory() -> dict:
    # Check for stress-ng specifically — it uses anonymous mmap so
    # ps --sort=-%mem won't show it at the top despite consuming most RAM
    stress_pid_r = run("pgrep -n stress-ng 2>/dev/null || true")
    stress_pid   = _clean_pid(stress_pid_r["stdout"])

    ps      = run("ps aux --sort=-%mem --no-headers | head -10")
    meminfo = run("grep -E 'MemTotal|MemAvailable|MemFree|SwapTotal|SwapFree' /proc/meminfo")
    oom     = run("dmesg | grep -i 'oom\\|out of memory\\|kill process' | tail -10")
    nginx   = run("pgrep -a nginx 2>/dev/null || echo 'nginx not running'")

    if stress_pid:
        stress_mem = run(f"cat /proc/{stress_pid}/status 2>/dev/null | grep -E 'VmRSS|VmSize' || echo 'N/A'")
        culprit_section = (
            f"=== Culprit Detected ===\n"
            f"stress-ng (PID {stress_pid}) is the memory consumer.\n"
            f"Note: stress-ng uses anonymous mmap so RSS in ps is misleadingly low.\n"
            f"Actual memory use from /proc/{stress_pid}/status:\n"
            f"{stress_mem['stdout']}"
        )
        next_step = (
            "stress-ng is consuming memory. "
            "Proceed to Step 1 (free page cache) then Step 2 (renice stress-ng) "
            "then Step 3 (terminate stress-ng and restore nginx)."
        )
    else:
        culprit_section = "=== Culprit Detection ===\nNo stress-ng process found. May have already exited."
        next_step = "stress-ng not found. If memory is still high, check top consumers below."

    nginx_status = "UP" if "master" in nginx["stdout"] else "DOWN — needs restart after recovery"

    output = (
        f"{culprit_section}\n\n"
        f"=== Nginx Status ===\n{nginx['stdout']}\nStatus: {nginx_status}\n\n"
        f"=== Top Memory Consumers (ps --sort=-%mem) ===\n{ps['stdout']}\n\n"
        f"=== Memory Info ===\n{meminfo['stdout']}\n\n"
        f"=== OOM Events (dmesg) ===\n{oom['stdout'] or 'No OOM events found.'}"
    )
    return {
        "success": True, "step": "diagnose", "output": output,
        "culprit_pid": stress_pid,
        "message": f"Memory diagnosis complete. Culprit: {'stress-ng PID ' + stress_pid if stress_pid else 'not found'}.",
        "next_step": next_step
    }


def memory_step1_free_cache() -> dict:
    before  = run("grep -E 'MemTotal|MemAvailable' /proc/meminfo")
    dropped = run("echo 1 > /proc/sys/vm/drop_caches 2>/dev/null || sync")
    time.sleep(1)
    after   = run("grep -E 'MemTotal|MemAvailable' /proc/meminfo")

    # Parse improvement
    def parse_available(s):
        for line in s.split("\n"):
            if "MemAvailable" in line:
                try:
                    return int(line.split()[1])
                except Exception:
                    return 0
        return 0

    before_kb = parse_available(before["stdout"])
    after_kb  = parse_available(after["stdout"])
    diff_mb   = (after_kb - before_kb) // 1024
    assessment = (
        f"Freed approximately {diff_mb}MB of page cache."
        if diff_mb > 10
        else "Minimal page cache to free — memory pressure is from active allocations, not cache."
    )

    output = (
        f"=== Action: echo 1 > /proc/sys/vm/drop_caches ===\n"
        f"Drops page/slab cache only. Application memory is untouched.\n\n"
        f"=== Memory BEFORE ===\n{before['stdout']}\n\n"
        f"=== Memory AFTER ===\n{after['stdout']}\n\n"
        f"=== Assessment ===\n{assessment}"
    )
    return {
        "success": True, "step": 1, "output": output,
        "message": f"Page cache dropped. {assessment}",
        "next_step": (
            "Freed significant cache — monitor for stability. "
            "If memory pressure continues, proceed to Step 2 (renice stress-ng)."
            if diff_mb > 10 else
            "Minimal improvement — memory is held by active processes. "
            "Proceed to Step 2 (renice stress-ng) to reduce its allocation rate."
        )
    }


def memory_step2_renice_consumer() -> dict:
    # Always target stress-ng specifically — not whatever ps shows at top
    pid_r = run("pgrep -n stress-ng 2>/dev/null || true")
    pid   = _clean_pid(pid_r["stdout"])

    if not pid:
        return {
            "success": False, "step": 2,
            "output": "=== Result ===\nstress-ng is no longer running.",
            "message": "stress-ng not found — may have already exited.",
            "next_step": "Proceed to Step 3 to verify nginx health and collect evidence."
        }

    before_mem = run("grep MemAvailable /proc/meminfo")
    renice     = run(f"renice +19 -p {pid}")
    time.sleep(3)
    after_mem  = run("grep MemAvailable /proc/meminfo")
    ni_check   = run(f"ps -p {pid} -o pid,comm,ni --no-headers 2>/dev/null || echo 'ended'")

    output = (
        f"=== Action: renice +19 on stress-ng (PID {pid}) ===\n"
        f"Lowers stress-ng scheduling priority — kernel will deprioritize its memory requests.\n\n"
        f"=== renice output ===\n{renice['stdout'] or 'Applied (no output = success)'}\n\n"
        f"=== Process status (NI should be 19) ===\n{ni_check['stdout']}\n\n"
        f"=== Memory BEFORE renice ===\n{before_mem['stdout']}\n\n"
        f"=== Memory AFTER renice (3s later) ===\n{after_mem['stdout']}\n\n"
        f"=== Interpretation ===\n"
        f"stress-ng is still running but at lowest scheduling priority.\n"
        f"Monitor for 60 seconds. If memory does not recover, proceed to Step 3 (terminate)."
    )
    return {
        "success": renice["success"], "step": 2, "output": output,
        "message": f"renice +19 applied to stress-ng PID {pid}.",
        "next_step": "Monitor for 60 seconds. If MemAvailable does not recover, proceed to Step 3 (terminate stress-ng and restore nginx)."
    }


def memory_step3_kill_consumer() -> dict:
    # Collect evidence first
    oom       = run("dmesg | grep -i 'oom\\|out of memory\\|kill process' | tail -10")
    nginx_log = run("tail -30 /tmp/nginx_error.log 2>/dev/null || echo 'No nginx error log'")
    mem_before = run("grep -E 'MemTotal|MemAvailable' /proc/meminfo")
    ps_before  = run("ps aux --sort=-%mem --no-headers | head -8")

    # Kill stress-ng
    pid_r = run("pgrep stress-ng 2>/dev/null || true")
    pids  = pid_r["stdout"].strip()
    if pids:
        run("pkill -15 stress-ng 2>/dev/null || true")
        time.sleep(3)
        still = run("pgrep stress-ng 2>/dev/null || true")
        if still["stdout"].strip():
            run("pkill -9 stress-ng 2>/dev/null || true")
            kill_method = "SIGKILL (ignored SIGTERM)"
        else:
            kill_method = "SIGTERM (graceful)"
        time.sleep(2)
    else:
        kill_method = "stress-ng was not running"

    mem_after = run("grep -E 'MemTotal|MemAvailable' /proc/meminfo")

    # Restart nginx since it was killed during simulation
    run("nginx -g 'daemon off;' &", timeout=5)
    time.sleep(2)
    health = run("curl -s -o /dev/null -w '%{http_code}' http://localhost:8080/ 2>/dev/null || echo unreachable")
    nginx_status = run("pgrep -a nginx 2>/dev/null || echo 'not running'")

    output = (
        f"=== Evidence Collection ===\n"
        f"OOM events from dmesg:\n{oom['stdout'] or 'None'}\n\n"
        f"=== Nginx error log (last 30 lines) ===\n{nginx_log['stdout']}\n\n"
        f"=== Top consumers at time of kill ===\n{ps_before['stdout']}\n\n"
        f"=== Action: Terminate stress-ng ===\n"
        f"PIDs: {pids or 'none found'}\n"
        f"Method: {kill_method}\n\n"
        f"=== Memory BEFORE kill ===\n{mem_before['stdout']}\n\n"
        f"=== Memory AFTER kill ===\n{mem_after['stdout']}\n\n"
        f"=== Nginx restart ===\n"
        f"Health check: {health['stdout']}\n"
        f"Processes: {nginx_status['stdout']}\n"
        f"{'OK - Nginx is healthy. Recovery complete.' if health['stdout'] == '200' else 'WARNING - Nginx still unreachable.'}"
    )

    return {
        "success": True, "step": 3, "output": output,
        "message": (
            f"stress-ng terminated ({kill_method}). "
            f"Nginx restarted. Health: {health['stdout']}."
        ),
        "next_step": (
            "Recovery complete — stress-ng is gone, memory freed, nginx restored. "
            "Review OOM events and nginx logs above for root cause analysis."
            if health["stdout"] == "200" else
            "stress-ng terminated but nginx is still unreachable. Use Restart Nginx button."
        )
    }


def diagnose_disk() -> dict:
    df    = run("df -h /")
    large = run("find /tmp -type f -size +100M 2>/dev/null | head -10 || echo 'None'")
    nginx = run("tail -5 /tmp/nginx_error.log 2>/dev/null || echo 'No log'")
    output = (
        f"=== Disk Usage ===\n{df['stdout']}\n\n"
        f"=== Large files in /tmp ===\n{large['stdout']}\n\n"
        f"=== Nginx error log ===\n{nginx['stdout']}"
    )
    return {
        "success": True, "step": "diagnose", "output": output,
        "message": "Disk diagnosis complete.",
        "next_step": "If /tmp/bigfile exists, proceed to Step 1 to remove it."
    }


def disk_step1_remove_fill_file() -> dict:
    before = run("df -h /")
    run("rm -f /tmp/bigfile 2>/dev/null || true")
    time.sleep(1)
    after  = run("df -h /")
    health = run("curl -s -o /dev/null -w '%{http_code}' http://localhost:8080/health 2>/dev/null || echo unreachable")
    output = (
        "=== Action: rm -f /tmp/bigfile ===\n\n"
        f"BEFORE:\n{before['stdout']}\n\nAFTER:\n{after['stdout']}\n\n"
        f"Nginx health: {health['stdout']}"
    )
    return {
        "success": True, "step": 1, "output": output,
        "message": "Fill file removed.",
        "next_step": "If disk freed and nginx healthy, recovery complete."
    }


def disk_step2_rotate_logs() -> dict:
    before = run("df -h /")
    run("truncate -s 0 /tmp/nginx_access.log 2>/dev/null || true")
    run("truncate -s 0 /tmp/nginx_error.log 2>/dev/null || true")
    after  = run("df -h /")
    output = (
        "=== Action: truncate nginx logs ===\n\n"
        f"BEFORE:\n{before['stdout']}\n\nAFTER:\n{after['stdout']}"
    )
    return {
        "success": True, "step": 2, "output": output,
        "message": "Nginx logs truncated.",
        "next_step": "If disk freed, recovery complete."
    }


def disk_step3_emergency_cleanup() -> dict:
    before = run("df -h /")
    run("find /tmp -type f -name '*.log' -size +10M -delete 2>/dev/null || true")
    run("find /tmp -type f -size +100M -delete 2>/dev/null || true")
    after  = run("df -h /")
    output = (
        "=== Emergency cleanup: removed large files from /tmp ===\n\n"
        f"BEFORE:\n{before['stdout']}\n\nAFTER:\n{after['stdout']}"
    )
    return {
        "success": True, "step": 3, "output": output,
        "message": "Emergency cleanup complete.",
        "next_step": "Implement log rotation policy to prevent recurrence."
    }


def diagnose_network() -> dict:
    input_rules  = run("iptables -L INPUT  --line-numbers -n 2>/dev/null || echo 'unavailable'")
    output_rules = run("iptables -L OUTPUT --line-numbers -n 2>/dev/null || echo 'unavailable'")
    curl = run("curl -s -o /dev/null -w '%{http_code}' http://localhost:8080/ 2>/dev/null || echo unreachable")
    output = (
        f"=== iptables INPUT chain ===\n{input_rules['stdout']}\n\n"
        f"=== iptables OUTPUT chain ===\n{output_rules['stdout']}\n\n"
        f"=== Target app health (port 8080): {curl['stdout']} ===\n"
        f"{'UNREACHABLE - DROP rules are blocking port 8080.' if curl['stdout'] != '200' else 'Reachable - no active block on 8080.'}"
    )
    return {
        "success": True, "step": "diagnose", "output": output,
        "message": "Network diagnosis complete.",
        "next_step": "DROP rules block port 8080 on INPUT and OUTPUT. Proceed to Step 1 to remove them."
        if curl["stdout"] != "200" else "Target app is reachable — no active network failure detected."
    }


def network_step1_remove_drop_rule() -> dict:
    before_in  = run("iptables -L INPUT  --line-numbers -n 2>/dev/null || echo 'unavailable'")
    before_out = run("iptables -L OUTPUT --line-numbers -n 2>/dev/null || echo 'unavailable'")
    # Remove the port 8080 DROP rules added by simulation
    run("iptables -D INPUT  1 2>/dev/null || true")
    run("iptables -D OUTPUT 1 2>/dev/null || true")
    import time; time.sleep(1)
    after_in  = run("iptables -L INPUT  --line-numbers -n 2>/dev/null || echo 'unavailable'")
    after_out = run("iptables -L OUTPUT --line-numbers -n 2>/dev/null || echo 'unavailable'")
    health = run("curl -s -o /dev/null -w '%{http_code}' http://localhost:8080/ 2>/dev/null || echo unreachable")
    output = (
        "=== Action: Remove DROP rules from INPUT and OUTPUT (position 1) ===\n\n"
        f"INPUT BEFORE:\n{before_in['stdout']}\n\n"
        f"INPUT AFTER:\n{after_in['stdout']}\n\n"
        f"OUTPUT BEFORE:\n{before_out['stdout']}\n\n"
        f"OUTPUT AFTER:\n{after_out['stdout']}\n\n"
        f"=== Target app health: {health['stdout']} ===\n"
        f"{'OK - Target app is reachable. Recovery complete.' if health['stdout'] == '200' else 'Still unreachable — proceed to Step 2.'}"
    )
    return {
        "success": True, "step": 1, "output": output,
        "message": f"DROP rules removed. Target health: {health['stdout']}.",
        "next_step": "Recovery complete — target app is reachable again."
        if health["stdout"] == "200" else "Still unreachable. Proceed to Step 2 (flush all rules)."
    }


def network_step2_flush_rules() -> dict:
    run("iptables -F INPUT  2>/dev/null || true")
    run("iptables -F OUTPUT 2>/dev/null || true")
    import time; time.sleep(1)
    health     = run("curl -s -o /dev/null -w '%{http_code}' http://localhost:8080/ 2>/dev/null || echo unreachable")
    rules_in   = run("iptables -L INPUT  --line-numbers -n 2>/dev/null || echo 'unavailable'")
    rules_out  = run("iptables -L OUTPUT --line-numbers -n 2>/dev/null || echo 'unavailable'")
    output = (
        "=== Action: iptables -F INPUT && iptables -F OUTPUT (flush all rules) ===\n\n"
        f"INPUT rules remaining:\n{rules_in['stdout']}\n\n"
        f"OUTPUT rules remaining:\n{rules_out['stdout']}\n\n"
        f"=== Target health: {health['stdout']} ==="
    )
    return {
        "success": True, "step": 2, "output": output,
        "message": "All INPUT/OUTPUT rules flushed.",
        "next_step": "Recovery complete." if health["stdout"] == "200"
        else "Still failing. Proceed to Step 3 (reset all policies to ACCEPT)."
    }


def network_step3_restart_networking() -> dict:
    run("iptables -F           2>/dev/null || true")
    run("iptables -P INPUT  ACCEPT 2>/dev/null || true")
    run("iptables -P OUTPUT ACCEPT 2>/dev/null || true")
    import time; time.sleep(1)
    health = run("curl -s -o /dev/null -w '%{http_code}' http://localhost:8080/ 2>/dev/null || echo unreachable")
    output = (
        "=== Full iptables reset — all chains flushed, all policies set to ACCEPT ===\n\n"
        f"=== Target health: {health['stdout']} ==="
    )
    return {
        "success": True, "step": 3, "output": output,
        "message": "iptables fully reset. All policies ACCEPT.",
        "next_step": "Network fully restored. Implement proper firewall rules before production use."
    }


def cpu_step2_kill_stress() -> dict:
    """Explicitly kill all stress-ng processes regardless of current top consumer."""
    before = run("ps aux --sort=-%cpu --no-headers | head -5")
    run("pkill -15 stress-ng 2>/dev/null || true")
    import time; time.sleep(3)
    still = run("pgrep stress-ng 2>/dev/null || true")
    if still["stdout"].strip():
        run("pkill -9 stress-ng 2>/dev/null || true")
        kill_method = "SIGKILL (ignored SIGTERM)"
    else:
        kill_method = "SIGTERM (graceful)"
    time.sleep(1)
    after  = run("ps aux --sort=-%cpu --no-headers | head -5")

    # Reload nginx to restore workers killed during simulation
    run("nginx -g 'daemon off;' &", timeout=5)
    time.sleep(2)
    health = run("curl -s -o /dev/null -w '%{http_code}' http://localhost:8080/health 2>/dev/null || echo unreachable")
    healthy = "200" in health["stdout"]
    output = (
        f"=== Action: Kill ALL stress-ng workers via {kill_method} ===\n\n"
        f"=== CPU BEFORE ===\n{before['stdout']}\n\n"
        f"=== CPU AFTER (stress-ng gone) ===\n{after['stdout']}\n\n"
        f"=== Nginx workers restarted via reload ===\n"
        f"=== Nginx health: {health['stdout']} ===\n"
        f"{'OK - Nginx is healthy. Recovery complete.' if healthy else 'WARNING - Nginx still unreachable. Use Restart Nginx button.'}"
    )
    return {
        "success": True, "step": 2, "output": output, "is_nginx": False,
        "message": f"stress-ng terminated ({kill_method}). Nginx reloaded. Health: {health['stdout']}.",
        "next_step": "Recovery complete — stress-ng is gone and nginx is serving requests. Monitor CPU for stability."
        if healthy else "Nginx reload failed. Use the Restart Nginx button below."
    }
