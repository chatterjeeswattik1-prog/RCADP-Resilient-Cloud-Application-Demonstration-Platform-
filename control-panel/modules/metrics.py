# modules/metrics.py
#
# Reads resource metrics from rcadp-target's cgroup where possible.
# The panel discovers the target's cgroup path dynamically via the
# Podman socket API, then reads the cgroup files directly from the host
# filesystem (which is bind-mounted into the panel via /sys/fs/cgroup).
#
# Cgroup v2 files used (on the TARGET container's cgroup):
#   memory.current  — bytes currently used
#   memory.max      — hard limit (512MB)
#   cpu.stat        — usage_usec (cumulative CPU microseconds)
#   cpuset.cpus     — pinned cores
#
# Falls back to host psutil if cgroup path cannot be determined.

import time
import os
import psutil
import httpx

from modules import demo
from modules.demo import DEMO_MODE

PODMAN_SOCKET = "/run/podman/podman.sock"
TARGET_NAME   = "rcadp-target"

# Cached cgroup base path — discovered once, reused
_cgroup_base: str = ""
_cgroup_base_ts: float = 0.0
_CACHE_TTL = 30.0  # re-discover every 30s in case of container restart


def _get_cgroup_base() -> str:
    """
    Discovers rcadp-target's cgroup path via the Podman socket.
    Returns the full host path to the container's cgroup directory,
    or empty string if unavailable.
    """
    global _cgroup_base, _cgroup_base_ts
    now = time.time()
    if _cgroup_base and (now - _cgroup_base_ts) < _CACHE_TTL:
        return _cgroup_base

    try:
        transport = httpx.HTTPTransport(uds=PODMAN_SOCKET)
        with httpx.Client(transport=transport, base_url="http://d") as client:
            r = client.get(f"/v4.0.0/containers/{TARGET_NAME}/json")
            if r.status_code != 200:
                return ""
            data = r.json()
            pid  = data.get("State", {}).get("Pid", 0)
            if not pid:
                return ""

        # Read the cgroup path from host /proc (mounted at /host/proc)
        cgroup_rel = ""
        with open(f"/host/proc/{pid}/cgroup") as f:
            for line in f:
                # format: 0::/user.slice/.../container
                parts = line.strip().split(":", 2)
                if len(parts) == 3:
                    cgroup_rel = parts[2]
                    break

        if not cgroup_rel:
            return ""

        # Try direct path first
        base = os.path.normpath("/sys/fs/cgroup" + cgroup_rel)
        if os.path.isdir(base):
            _cgroup_base    = base
            _cgroup_base_ts = now
            return base

        # The cgroup_rel from inside a container namespace is often relative
        # (e.g. /../../libpod-xxx.scope/container) and normpath collapses it
        # to something outside /sys/fs/cgroup. Instead, search the user slice
        # tree for a container cgroup with memory.max == 536870912 (512MB).
        search_root = "/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/user.slice"
        base = ""
        if os.path.isdir(search_root):
            for pod_dir in os.listdir(search_root):
                pod_path = os.path.join(search_root, pod_dir)
                if not os.path.isdir(pod_path):
                    continue
                for scope_dir in os.listdir(pod_path):
                    container_path = os.path.join(pod_path, scope_dir, "container")
                    if os.path.isdir(container_path):
                        try:
                            with open(os.path.join(container_path, "memory.max")) as mf:
                                if mf.read().strip() == "536870912":  # 512MB
                                    base = container_path
                                    break
                        except Exception:
                            pass
                if base:
                    break

        if base and os.path.isdir(base):
            _cgroup_base    = base
            _cgroup_base_ts = now
            return base

    except Exception:
        pass

    return ""


def _read(path: str) -> str:
    try:
        with open(path) as f:
            return f.read().strip()
    except Exception:
        return ""


def _parse_cpu_stat(raw: str) -> int:
    for line in raw.splitlines():
        if line.startswith("usage_usec"):
            try:
                return int(line.split()[1])
            except Exception:
                return -1
    return -1


def get_cpu_percent() -> float:
    base = _get_cgroup_base()
    if base:
        t1 = _parse_cpu_stat(_read(f"{base}/cpu.stat"))
        if t1 >= 0:
            time.sleep(1)
            t2 = _parse_cpu_stat(_read(f"{base}/cpu.stat"))
            if t2 > t1:
                pinned = _read(f"{base}/cpuset.cpus")
                try:
                    if "-" in pinned:
                        p = pinned.split("-")
                        num_cores = int(p[1]) - int(p[0]) + 1
                    elif "," in pinned:
                        num_cores = len(pinned.split(","))
                    else:
                        num_cores = 1
                except Exception:
                    num_cores = 2
                delta    = t2 - t1
                max_usec = num_cores * 1_000_000
                return min(round((delta / max_usec) * 100, 1), 100.0)

    return round(psutil.cpu_percent(interval=1), 1)


def get_memory() -> dict:
    base = _get_cgroup_base()
    if base:
        try:
            current = int(_read(f"{base}/memory.current"))
            max_raw = _read(f"{base}/memory.max")
            limit   = int(max_raw) if max_raw not in ("", "max") else -1
            if limit > 0:
                return {
                    "total_mb": round(limit   / 1024 / 1024, 1),
                    "used_mb":  round(current / 1024 / 1024, 1),
                    "percent":  round((current / limit) * 100, 1),
                    "source":   "cgroup"
                }
        except Exception:
            pass

    mem = psutil.virtual_memory()
    return {
        "total_mb": round(mem.total / 1024 / 1024, 1),
        "used_mb":  round(mem.used  / 1024 / 1024, 1),
        "percent":  mem.percent,
        "source":   "host"
    }


def get_disk() -> dict:
    try:
        disk   = psutil.disk_usage("/tmp")
        source = "/tmp (tmpfs 3GB)"
    except Exception:
        disk   = psutil.disk_usage("/")
        source = "/"
    return {
        "total_gb": round(disk.total / 1024 / 1024 / 1024, 1),
        "used_gb":  round(disk.used  / 1024 / 1024 / 1024, 1),
        "percent":  disk.percent,
        "source":   source
    }


def get_all_metrics() -> dict:
    if DEMO_MODE:
        return demo.metrics()
    return {
        "cpu":    get_cpu_percent(),
        "memory": get_memory(),
        "disk":   get_disk()
    }
