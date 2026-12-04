"""
modules/demo.py — Demo mode: an emulated rcadp-target for serverless hosting.

On a real host the control panel drives the `rcadp-target` container through
the Podman socket (see executor.py). Serverless platforms such as Vercel have
no container runtime, no iptables and no shared memory between requests, so
demo mode swaps the lowest layer for an in-process emulation:

  * executor.run()   -> execute(): interprets the exact shell commands that
                        simulation.py / recovery.py / logs.py issue, against a
                        small virtual model of the target (nginx master and
                        workers, stress-ng, /tmp/bigfile, iptables chains,
                        nginx logs, dmesg).
  * metrics          -> metrics(): CPU / memory / disk derived from that model.
  * state.py store   -> lives in the same per-visitor session.

The whole session (target model + simulation/recovery state) is stored in a
compressed cookie, so every visitor gets an isolated sandbox and nothing has
to persist on the server. Nothing in this module ever executes a real command.

Demo mode is enabled when RCADP_DEMO_MODE=1 or when running on Vercel.
"""
import base64
import contextvars
import json
import math
import os
import random
import re
import time
import zlib
from datetime import datetime, timezone

DEMO_MODE = (
    os.environ.get("RCADP_DEMO_MODE", "").lower() in ("1", "true", "yes")
    or bool(os.environ.get("VERCEL"))
)

COOKIE_NAME    = "rcadp_demo"
COOKIE_MAX_AGE = 24 * 3600
_COOKIE_BUDGET = 3800          # browsers cap a cookie at ~4096 bytes

MEM_LIMIT_MB  = 512            # mirrors --memory 512m in start.sh
DISK_TOTAL_GB = 3.0            # mirrors --tmpfs /tmp:size=3g
CORES         = 2              # mirrors --cpuset-cpus=0-1
VM_CAP_MB     = 452            # above this the cgroup OOM killer steps in

ACCESS_LOG = "/tmp/nginx_access.log"
ERROR_LOG  = "/tmp/nginx_error.log"


# ── Session plumbing ──────────────────────────────────────────────────────

class Session:
    def __init__(self, data: dict, dirty: bool = False):
        self.data  = data
        self.dirty = dirty


_current: contextvars.ContextVar = contextvars.ContextVar("rcadp_demo_session", default=None)


def current_session():
    return _current.get()


def bind(session):
    """Attach a session to the current context; returns a reset token."""
    return _current.set(session)


def unbind(token):
    _current.reset(token)


def mark_dirty():
    s = _current.get()
    if s is not None:
        s.dirty = True


def _new_target(now: float) -> dict:
    boot = now - random.randint(2 * 3600, 6 * 3600)
    return {
        "boot":     boot,
        "next_pid": 40,
        "nginx":    {"master": 7, "workers": [8, 9], "since": boot + 2},
        "stress":   None,
        "nice":     {},
        "bigfile_gb": 0,
        "rules":    {"INPUT": [], "OUTPUT": []},
        "policy":   {"INPUT": "ACCEPT", "OUTPUT": "ACCEPT"},
        "access_cleared": 0,
        "error_cleared":  0,
        "cache_dropped":  0,
        "outages":  [],
        "errlog": [
            [boot + 2, "notice", '7#7: using the "epoll" event method'],
            [boot + 2, "notice", "7#7: nginx/1.20.1"],
            [boot + 2, "notice", "7#7: start worker processes"],
            [boot + 2, "notice", "7#7: start worker process 8"],
            [boot + 2, "notice", "7#7: start worker process 9"],
        ],
        "dmesg": [
            [boot + 0.000001, "Linux version 5.14.0-503.el9.x86_64 (mockbuild@centos) #1 SMP PREEMPT_DYNAMIC"],
            [boot + 0.412000, "x86/fpu: Supporting XSAVE feature 0x001: 'x87 floating point registers'"],
            [boot + 1.904120, "cgroup: Using cgroup v2 hierarchy"],
            [boot + 1.931270, "podman0: port 1(veth0) entered blocking state"],
            [boot + 1.931500, "podman0: port 1(veth0) entered forwarding state"],
            [boot + 1.962000, "IPv6: ADDRCONF(NETDEV_CHANGE): veth0: link becomes ready"],
        ],
    }


def new_session_data(now: float = None) -> dict:
    now = now or time.time()
    return {
        "v":   1,
        "app": {"active_simulation": None, "simulation_message": "", "recovery": {}},
        "t":   _new_target(now),
    }


def reset_session():
    s = _current.get()
    if s is not None:
        s.data  = new_session_data()
        s.dirty = True


def load_session(raw: str) -> Session:
    if raw:
        try:
            data = json.loads(zlib.decompress(base64.urlsafe_b64decode(raw.encode())))
            if (isinstance(data, dict) and data.get("v") == 1
                    and isinstance(data.get("app"), dict) and isinstance(data.get("t"), dict)):
                return Session(data)
        except Exception:
            pass
    return Session(new_session_data(), dirty=True)


def _encode(data: dict) -> str:
    raw = json.dumps(data, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(zlib.compress(raw, 9)).decode()


def dump_session(session: Session) -> str:
    """Serialise for the cookie, trimming recovery output if it would not fit."""
    data = session.data
    enc  = _encode(data)
    if len(enc) <= _COOKIE_BUDGET:
        return enc
    data = json.loads(json.dumps(data))
    for keep in (900, 300, 0):
        for steps in data["app"].get("recovery", {}).values():
            for result in steps.values():
                out = result.get("output", "")
                if isinstance(out, str) and len(out) > keep:
                    result["output"] = (out[-keep:] if keep else "") + \
                        "\n[earlier output trimmed — demo sessions are stored in a cookie]"
        enc = _encode(data)
        if len(enc) <= _COOKIE_BUDGET:
            return enc
    data["app"]["recovery"] = {}
    data["t"]["errlog"] = data["t"]["errlog"][-4:]
    data["t"]["dmesg"]  = data["t"]["dmesg"][-4:]
    return _encode(data)


# ── Sleep shim: shorter waits keep serverless invocations snappy ─────────

class _FastTime:
    def __init__(self, factor: float):
        self._factor = factor

    def sleep(self, seconds):
        time.sleep(seconds * self._factor)

    def __getattr__(self, name):
        return getattr(time, name)


def speed_up(*modules, factor: float = 0.4):
    for m in modules:
        m.time = _FastTime(factor)


# ── Virtual target model ──────────────────────────────────────────────────

def _target() -> dict:
    s = _current.get()
    if s is None:
        raise RuntimeError("no demo session bound to this request")
    return s.data["t"]


def _new_pid(t) -> int:
    t["next_pid"] += random.randint(1, 9)
    return t["next_pid"]


def _alive_stress(t, now):
    s = t.get("stress")
    return s if s and now < s["end"] else None


def _nginx_running(t) -> bool:
    return bool(t["nginx"]["master"]) and bool(t["nginx"]["workers"])


def _blocked(t) -> bool:
    for chain in ("INPUT", "OUTPUT"):
        if t["policy"].get(chain) == "DROP":
            return True
        for r in t["rules"].get(chain, []):
            if r["target"] == "DROP" and "8080" in r["match"]:
                return True
    return False


def _serving(t) -> bool:
    return _nginx_running(t) and not _blocked(t)


def _disk_used_gb(t) -> float:
    return t["bigfile_gb"] + 0.02


def _mem(t, now):
    """Returns (anonymous MB in use, page-cache MB)."""
    used = 27.0
    if _nginx_running(t):
        used += 4.1 + 6.1 * len(t["nginx"]["workers"])
    st = _alive_stress(t, now)
    if st:
        used += 5.3
        if st["kind"] == "vm":
            used += min(st["vm_mb"], VM_CAP_MB)
    if t["cache_dropped"]:
        cache = min(21.0, 1.6 + (now - t["cache_dropped"]) / 20.0)
    else:
        cache = 21.0
    return used, cache


def _log(t, key, entry, cap=14):
    t[key].append(entry)
    t[key] = sorted(t[key], key=lambda e: e[0])[-cap:]


def _errlog(t, now, level, text):
    _log(t, "errlog", [now, level, text])


def _sync_outage(t, now):
    up = _serving(t) and _disk_used_gb(t) < DISK_TOTAL_GB * 0.99
    outs = t["outages"]
    open_ = bool(outs) and outs[-1][1] is None
    if not up and not open_:
        outs.append([now, None])
    elif up and open_:
        outs[-1][1] = now
    t["outages"] = outs[-6:]


def _processes(t, now):
    rng   = random.Random(int(now))
    procs = []

    def add(pid, cmd, comm, cpu, rss, vsz, start, stat="S"):
        procs.append({
            "pid": pid, "cmd": cmd, "comm": comm, "cpu": round(cpu, 1),
            "rss": int(rss), "vsz": int(vsz), "start": start, "stat": stat,
            "ni": int(t["nice"].get(str(pid), 0)),
        })

    add(1, "/bin/bash /start.sh", "start.sh", 0.0, 3320, 12052, t["boot"], "Ss")
    ng = t["nginx"]
    if ng["master"]:
        add(ng["master"], "nginx: master process nginx -g daemon off;", "nginx",
            0.0, 4180, 10612, ng["since"])
    for w in ng["workers"]:
        add(w, "nginx: worker process", "nginx", rng.uniform(0.0, 0.4), 6244, 14964, ng["since"])
    st = _alive_stress(t, now)
    if st:
        pids = st["pids"]
        add(pids[0], st["cmd"], "stress-ng", 0.0, 5412, 41020, st["start"], "SL")
        if st["kind"] == "cpu":
            for p in pids[1:]:
                add(p, "stress-ng-cpu [run]", "stress-ng-cpu", rng.uniform(97.5, 99.9),
                    4096, 41020, st["start"], "R")
        else:
            mb = min(st["vm_mb"], VM_CAP_MB)
            add(pids[1], "stress-ng-vm [run]", "stress-ng-vm", rng.uniform(96.0, 99.8),
                mb * 1024, (st["vm_mb"] + 40) * 1024, st["start"], "R")
    return procs


def _find(t, now, pid):
    return next((p for p in _processes(t, now) if p["pid"] == pid), None)


def _hhmm(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%H:%M")


def _cputime(p, now):
    secs = int(p["cpu"] / 100.0 * max(0.0, now - p["start"]))
    return f"{secs // 60}:{secs % 60:02d}"


def _ps_line(p, now):
    mem = p["rss"] / (MEM_LIMIT_MB * 1024) * 100
    return (f"root     {p['pid']:>7} {p['cpu']:>4.1f} {mem:>4.1f} {p['vsz']:>6} {p['rss']:>6} ?        "
            f"{p['stat']:<4} {_hhmm(p['start'])}  {_cputime(p, now):>5} {p['cmd']}")


# ── nginx / stress-ng lifecycle ───────────────────────────────────────────

def _start_nginx(t, now):
    if t["nginx"]["master"]:
        _errlog(t, now, "emerg", 'bind() to 0.0.0.0:8080 failed (98: Address already in use)')
        return
    master  = _new_pid(t)
    workers = [_new_pid(t), _new_pid(t)]
    t["nginx"] = {"master": master, "workers": workers, "since": now}
    _errlog(t, now, "notice", f'{master}#{master}: using the "epoll" event method')
    _errlog(t, now, "notice", f"{master}#{master}: start worker processes")
    for w in workers:
        _errlog(t, now, "notice", f"{master}#{master}: start worker process {w}")


def _kill_nginx(t, now, sig):
    ng = t["nginx"]
    if not ng["master"] and not ng["workers"]:
        return False
    if sig == 15 and ng["master"]:
        m = ng["master"]
        _errlog(t, now, "notice", f"{m}#{m}: signal 15 (SIGTERM) received, exiting")
        _errlog(t, now, "notice", f"{m}#{m}: exit")
    for pid in [ng["master"]] + ng["workers"]:
        t["nice"].pop(str(pid), None)
    t["nginx"] = {"master": None, "workers": [], "since": now}
    return True


def _kill_stress(t, now):
    st = _alive_stress(t, now)
    if not st:
        return False
    for pid in st["pids"]:
        t["nice"].pop(str(pid), None)
    t["stress"] = None
    return True


def _start_background(t, now, cmd):
    m_cpu = re.search(r"stress-ng --cpu (\d+) --timeout (\d+)s", cmd)
    m_vm  = re.search(r"stress-ng --vm (\d+) --vm-bytes (\d+)M .*--timeout (\d+)s", cmd)
    if not (m_cpu or m_vm):
        return
    _kill_stress(t, now)
    parent = _new_pid(t)
    if m_cpu:
        workers = [_new_pid(t) for _ in range(CORES)]
        t["stress"] = {"kind": "cpu", "cmd": cmd, "start": now, "end": now + int(m_cpu.group(2)),
                       "pids": [parent] + workers, "vm_mb": 0}
    else:
        vm_mb  = int(m_vm.group(2))
        worker = _new_pid(t)
        t["stress"] = {"kind": "vm", "cmd": cmd, "start": now, "end": now + int(m_vm.group(3)),
                       "pids": [parent, worker], "vm_mb": vm_mb}
        if vm_mb > VM_CAP_MB:
            ts = now + 2.5
            _log(t, "dmesg", [ts, "stress-ng-vm invoked oom-killer: gfp_mask=0xcc0(GFP_KERNEL), order=0, oom_score_adj=0"])
            _log(t, "dmesg", [ts, f"memory: usage {MEM_LIMIT_MB * 1024}kB, limit {MEM_LIMIT_MB * 1024}kB, failcnt 1873"])
            _log(t, "dmesg", [ts, f"oom-kill:constraint=CONSTRAINT_MEMCG,nodemask=(null),cpuset=rcadp-target,"
                                  f"mems_allowed=0,task=stress-ng-vm,pid={worker},uid=0"])
            _log(t, "dmesg", [ts, f"Memory cgroup out of memory: Killed process {worker} (stress-ng-vm) "
                                  f"total-vm:{(vm_mb + 40) * 1024}kB, anon-rss:{VM_CAP_MB * 1024}kB, "
                                  "file-rss:0kB, shmem-rss:0kB, UID:0 pgtables:948kB oom_score_adj:0"])


# ── Synthesised log files ─────────────────────────────────────────────────

_REQUESTS = [
    ('GET /health HTTP/1.1',      200,    3, "curl/7.76.1"),
    ('GET /health HTTP/1.1',      200,    3, "kube-probe/1.29"),
    ('GET / HTTP/1.1',            200, 1046, "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0"),
    ('GET / HTTP/1.1',            304,    0, "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36"),
    ('GET /health HTTP/1.1',      200,    3, "curl/7.76.1"),
    ('GET /favicon.ico HTTP/1.1', 404,  153, "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0"),
]
_CLIENTS = ["10.88.0.1", "10.88.0.1", "10.88.0.1", "192.168.122.14", "172.16.4.21"]


def _access_line(tick):
    h = zlib.crc32(str(tick).encode())
    req, status, size, ua = _REQUESTS[h % len(_REQUESTS)]
    ip = _CLIENTS[(h >> 8) % len(_CLIENTS)]
    ts = datetime.fromtimestamp(tick, timezone.utc).strftime("%d/%b/%Y:%H:%M:%S +0000")
    return f'{ip} - - [{ts}] "{req}" {status} {size} "-" "{ua}"'


def _access_lines(t, now, n):
    start = max(t["boot"] + 3, t["access_cleared"])
    outs  = t["outages"]
    lines = []
    tick  = int(now // 2) * 2
    while len(lines) < n and tick >= start:
        o = next((o for o in outs if o[0] <= tick < (o[1] if o[1] is not None else math.inf)), None)
        if o:
            tick = int(o[0] // 2) * 2 - 2
            continue
        if zlib.crc32(b"s%d" % tick) % 4:
            lines.append(_access_line(tick))
        tick -= 2
    return list(reversed(lines))


def _error_lines(t, n):
    out = []
    for ts, level, text in t["errlog"]:
        if ts >= t["error_cleared"]:
            stamp = datetime.fromtimestamp(ts, timezone.utc).strftime("%Y/%m/%d %H:%M:%S")
            out.append(f"{stamp} [{level}] {text}")
    return out[-n:]


def _dmesg_lines(t, now):
    return [f"[{ts - t['boot']:12.6f}] {text}" for ts, text in t["dmesg"] if ts <= now]


# ── Command interpreter ───────────────────────────────────────────────────

def execute(command: str) -> dict:
    """Emulates executor.run() against the session's virtual target."""
    session = _current.get()
    if session is None:
        return {"success": False, "stdout": "", "stderr": "demo session unavailable",
                "returncode": -1, "command": command}
    t      = session.data["t"]
    now    = time.time()
    before = json.dumps(t, sort_keys=True)
    try:
        out, rc = _run_chain(t, " ".join(command.split()), now)
        _sync_outage(t, now)
    except Exception as e:                 # a corrupt cookie must never 500 the UI
        session.data["t"] = _new_target(now)
        out, rc = f"demo sandbox error ({e}); target was reset", 1
    if json.dumps(session.data["t"], sort_keys=True) != before:
        session.dirty = True
    return {"success": rc == 0, "stdout": out.strip(), "stderr": "",
            "returncode": rc, "command": command}


def _run_chain(t, cmd, now):
    """Handles `a || b || c` fallbacks; each segment is emulated on its own."""
    outputs, rc = [], 1
    for seg in cmd.split(" || "):
        seg = seg.replace(" 2>/dev/null", "").strip()
        out, rc = _run_one(t, seg, now)
        if out:
            outputs.append(out)
        if rc == 0:
            break
    return "".join(outputs), rc


def _run_one(t, c, now):  # noqa: C901 — a flat dispatch table reads best here
    m = re.fullmatch(r"echo '(.*)' > /tmp/cmd", c)
    if m:
        _start_background(t, now, m.group(1).replace("'\\''", "'"))
        return "", 0

    if c in ("true", "sync"):
        return "", 0

    if c == "echo 1 > /proc/sys/vm/drop_caches":
        t["cache_dropped"] = now
        return "", 0

    m = re.fullmatch(r"echo '?(.*?)'?", c)
    if m:
        return m.group(1), 0

    # ── processes ──
    m = re.fullmatch(r"pgrep(?: (-n|-a))? (\S+)", c)
    if m:
        flag, name = m.groups()
        hits = sorted((p for p in _processes(t, now) if name in p["comm"]), key=lambda p: p["pid"])
        if not hits:
            return "", 1
        if flag == "-n":
            return str(hits[-1]["pid"]), 0
        if flag == "-a":
            return "\n".join(f"{p['pid']} {p['cmd']}" for p in hits), 0
        return "\n".join(str(p["pid"]) for p in hits), 0

    m = re.fullmatch(r"pkill -(\d+) (\S+)", c)
    if m:
        sig, name = int(m.group(1)), m.group(2)
        if "stress-ng".startswith(name) or name.startswith("stress-ng"):
            return "", 0 if _kill_stress(t, now) else 1
        if name == "nginx":
            return "", 0 if _kill_nginx(t, now, sig) else 1
        return "", 1

    m = re.fullmatch(r"kill -(\d+) \$\(pgrep (\S+).*\)", c)
    if m:
        if m.group(2) == "nginx":
            return "", 0 if _kill_nginx(t, now, int(m.group(1))) else 1
        return "", 1

    m = re.fullmatch(r"kill -(\d+) (\d+)", c)
    if m:
        sig, pid = int(m.group(1)), int(m.group(2))
        ng = t["nginx"]
        if pid == ng["master"]:
            _kill_nginx(t, now, sig)
            return "", 0
        if pid in ng["workers"]:
            new = _new_pid(t)
            ng["workers"] = [new if w == pid else w for w in ng["workers"]]
            m_ = ng["master"]
            how = "exited on signal 9" if sig == 9 else "exited with code 0"
            _errlog(t, now, "alert" if sig == 9 else "notice", f"{m_}#{m_}: worker process {pid} {how}")
            _errlog(t, now, "notice", f"{m_}#{m_}: start worker process {new}")
            return "", 0
        st = _alive_stress(t, now)
        if st and pid in st["pids"]:
            _kill_stress(t, now)
            return "", 0
        return f"bash: kill: ({pid}) - No such process", 1

    if c == "ps aux | grep nginx | grep -v grep":
        lines = [_ps_line(p, now) for p in _processes(t, now) if "nginx" in p["cmd"]]
        return "\n".join(lines), 0 if lines else 1

    m = re.fullmatch(r"ps aux --sort=-%(cpu|mem) --no-headers \| head -(\d+)", c)
    if m:
        key = "cpu" if m.group(1) == "cpu" else "rss"
        procs = sorted(_processes(t, now), key=lambda p: p[key], reverse=True)
        return "\n".join(_ps_line(p, now) for p in procs[: int(m.group(2))]), 0

    m = re.fullmatch(r"ps -p (\d+) -o (\S+) --no-headers", c)
    if m:
        p = _find(t, now, int(m.group(1)))
        if not p:
            return "", 1
        fmt = {"pid": f"{p['pid']:>7}", "comm": f"{p['comm']:<15}",
               "%cpu": f"{p['cpu']:>4.1f}", "ni": f"{p['ni']:>3}"}
        return " ".join(fmt.get(f, "-") for f in m.group(2).split(",")), 0

    m = re.fullmatch(r"renice ([+-]?\d+) -p (\d+)", c)
    if m:
        new, pid = int(m.group(1)), int(m.group(2))
        p = _find(t, now, pid)
        if not p:
            return f"renice: failed to set priority for {pid} (process ID): No such process", 1
        t["nice"][str(pid)] = new
        return f"{pid} (process ID) old priority {p['ni']}, new priority {new}", 0

    m = re.fullmatch(r"cat /proc/(\d+)/status \| grep -E 'VmRSS\|VmSize'", c)
    if m:
        p = _find(t, now, int(m.group(1)))
        if not p:
            return "", 1
        return f"VmSize:\t  {p['vsz']} kB\nVmRSS:\t  {p['rss']} kB", 0

    if c == "uptime":
        st   = _alive_stress(t, now)
        goal = (2.0 if st["kind"] == "cpu" else 1.0) if st else 0.02
        age  = (now - st["start"]) if st else 3600

        def la(window):
            return goal * (1 - math.exp(-age / window)) + 0.02

        up    = int(now - t["boot"])
        clock = datetime.fromtimestamp(now, timezone.utc).strftime("%H:%M:%S")
        return (f" {clock} up {up // 3600}:{(up % 3600) // 60:02d},  0 users,  "
                f"load average: {la(60):.2f}, {la(300):.2f}, {la(900):.2f}"), 0

    if c == "nproc":
        return str(CORES), 0

    # ── nginx ──
    if c == "nginx -s reload":
        ng = t["nginx"]
        if not ng["master"]:
            _errlog(t, now, "error", 'invalid PID number "" in "/tmp/nginx.pid"')
            return "", 1
        m_ = ng["master"]
        _errlog(t, now, "notice", f"{_new_pid(t)}#0: signal process started")
        _errlog(t, now, "notice", f"{m_}#{m_}: signal 1 (SIGHUP) received, reconfiguring")
        ng["workers"] = [_new_pid(t), _new_pid(t)]
        _errlog(t, now, "notice", f"{m_}#{m_}: start worker processes")
        return "", 0

    if c == "nginx -g 'daemon off;' &":
        _start_nginx(t, now)
        return "", 0

    m = re.fullmatch(r"curl .*http://localhost:8080\S*", c)
    if m:
        return ("200", 0) if _serving(t) else ("", 7)

    # ── memory / kernel ──
    m = re.fullmatch(r"grep (?:-E )?'?([^']+?)'? /proc/meminfo", c)
    if m:
        used, cache = _mem(t, now)
        total = MEM_LIMIT_MB * 1024
        free  = max(0, int((MEM_LIMIT_MB - used - cache) * 1024))
        avail = free + int(cache * 0.85 * 1024)
        rows  = [("MemTotal", total), ("MemFree", free), ("MemAvailable", avail),
                 ("Buffers", 0), ("Cached", int(cache * 1024)), ("SwapTotal", 0), ("SwapFree", 0)]
        want  = m.group(1).split("|")
        return "\n".join(f"{k + ':':<16}{v:>8} kB" for k, v in rows if any(w in k for w in want)), 0

    m = re.fullmatch(r"dmesg \| grep -i '(.+)' \| tail -(\d+)", c)
    if m:
        alts  = [a.lower() for a in m.group(1).split("\\|")]
        lines = [l for l in _dmesg_lines(t, now) if any(a in l.lower() for a in alts)]
        return "\n".join(lines[-int(m.group(2)):]), 0

    m = re.fullmatch(r"dmesg \| tail -n (\d+)", c)
    if m:
        return "\n".join(_dmesg_lines(t, now)[-int(m.group(1)):]), 0

    # ── files & logs ──
    m = re.fullmatch(r"tail -(?:n )?(\d+) (\S+)", c)
    if m:
        n, path = int(m.group(1)), m.group(2)
        if path == ACCESS_LOG:
            return "\n".join(_access_lines(t, now, n)), 0
        if path == ERROR_LOG:
            return "\n".join(_error_lines(t, n)), 0
        return f"tail: cannot open '{path}' for reading: No such file or directory", 1

    m = re.fullmatch(r"truncate -s 0 (\S+)", c)
    if m:
        if m.group(1) == ACCESS_LOG:
            t["access_cleared"] = now
        elif m.group(1) == ERROR_LOG:
            t["error_cleared"] = now
        return "", 0

    if c == "test -f /tmp/bigfile && echo yes":
        return ("yes", 0) if t["bigfile_gb"] else ("", 1)

    if c == "df -h /":
        used  = _disk_used_gb(t)
        avail = DISK_TOTAL_GB - used

        def h(gb):
            return f"{gb:.1f}G" if gb >= 1 else f"{gb * 1024:.0f}M"

        pct = math.ceil(used / DISK_TOTAL_GB * 100)
        return ("Filesystem      Size  Used Avail Use% Mounted on\n"
                f"overlay         {h(DISK_TOTAL_GB):>4}  {h(used):>4}  {h(avail):>4} {pct:>3}% /"), 0

    if c == "df -k / | tail -1 | awk '{print $4}'":
        return str(int((DISK_TOTAL_GB - _disk_used_gb(t)) * 1024 * 1024)), 0

    m = re.fullmatch(r"fallocate -l (\d+)G /tmp/bigfile", c)
    if m:
        size = int(m.group(1))
        if size > DISK_TOTAL_GB - 0.02:
            return "fallocate: fallocate failed: No space left on device", 1
        t["bigfile_gb"] = max(t["bigfile_gb"], size)
        return "", 0

    if c == "rm -f /tmp/bigfile":
        t["bigfile_gb"] = 0
        return "", 0

    m = re.fullmatch(r"find /tmp -type f -size \+100M \| head -\d+", c)
    if m:
        return ("/tmp/bigfile" if t["bigfile_gb"] else ""), 0

    if c == "find /tmp -type f -size +100M -delete":
        t["bigfile_gb"] = 0
        return "", 0

    if c == "find /tmp -type f -name '*.log' -size +10M -delete":
        return "", 0

    # ── iptables ──
    if c.startswith("iptables "):
        return _iptables(t, c)

    return f"bash: {c.split()[0]}: not available in the demo sandbox", 127


def _iptables(t, c):
    m = re.fullmatch(r"iptables -L (\w+) -n \| grep DROP", c)
    if m:
        lines = [l for l in _ipt_list(t, m.group(1), False).splitlines() if "DROP" in l]
        return "\n".join(lines), 0 if lines else 1

    m = re.fullmatch(r"iptables -L (\w+) (--line-numbers )?-n", c)
    if m:
        return _ipt_list(t, m.group(1), bool(m.group(2))), 0

    m = re.fullmatch(r"iptables -I (\w+) (\d+) -p (\w+) --(dport|sport) (\d+) -j (\w+)", c)
    if m:
        chain, pos, prot, kind, port, target = m.groups()
        rule = {"target": target, "prot": prot, "match": f"{prot} {kind[0]}pt:{port}"}
        t["rules"].setdefault(chain, []).insert(int(pos) - 1, rule)
        return "", 0

    m = re.fullmatch(r"iptables -D (\w+) (\d+)", c)
    if m:
        rules = t["rules"].setdefault(m.group(1), [])
        idx = int(m.group(2)) - 1
        if idx >= len(rules):
            return "iptables: Index of deletion too big.", 1
        rules.pop(idx)
        return "", 0

    m = re.fullmatch(r"iptables -F(?: (\w+))?", c)
    if m:
        for chain in ([m.group(1)] if m.group(1) else list(t["rules"])):
            t["rules"][chain] = []
        return "", 0

    m = re.fullmatch(r"iptables -P (\w+) (ACCEPT|DROP)", c)
    if m:
        t["policy"][m.group(1)] = m.group(2)
        return "", 0

    return "iptables: emulated rule set does not support this command", 2


def _ipt_list(t, chain, numbers):
    head = f"Chain {chain} (policy {t['policy'].get(chain, 'ACCEPT')})\n"
    cols = "target     prot opt source               destination         "
    rows = []
    for i, r in enumerate(t["rules"].get(chain, []), 1):
        row = f"{r['target']:<10} {r['prot']:<4} --  0.0.0.0/0            0.0.0.0/0            {r['match']}"
        rows.append(f"{i:<4} {row}" if numbers else row)
    return head + ("num  " if numbers else "") + cols + ("\n" + "\n".join(rows) if rows else "")


# ── Metrics & live log stream ─────────────────────────────────────────────

def metrics() -> dict:
    t   = _target()
    now = time.time()
    rng = random.Random(int(now * 10))
    st  = _alive_stress(t, now)
    if st and st["kind"] == "cpu":
        cpu = rng.uniform(97.0, 100.0)
    elif st:
        cpu = rng.uniform(48.0, 53.0)          # one vm worker pins one of two cores
    else:
        cpu = rng.uniform(0.6, 3.4) if _serving(t) else rng.uniform(0.2, 1.1)

    used, cache = _mem(t, now)
    mem_used = min(MEM_LIMIT_MB, used + cache + rng.uniform(-0.4, 0.4))
    disk_used = _disk_used_gb(t)
    return {
        "cpu": round(cpu, 1),
        "memory": {
            "total_mb": float(MEM_LIMIT_MB),
            "used_mb":  round(mem_used, 1),
            "percent":  round(mem_used / MEM_LIMIT_MB * 100, 1),
            "source":   "cgroup",
        },
        "disk": {
            "total_gb": DISK_TOTAL_GB,
            "used_gb":  round(disk_used, 1),
            "percent":  round(disk_used / DISK_TOTAL_GB * 100, 1),
            "source":   "/tmp (tmpfs 3GB)",
        },
    }


def stream_access_log(session, seconds: int = 20):
    """
    Bounded SSE stream: serverless functions cannot hold a connection open
    forever, so the stream ends after `seconds` and EventSource reconnects
    (picking up any state changes made in the meantime).
    """
    yield "retry: 1500\n\n"
    last = None
    for _ in range(seconds):
        token = _current.set(session)
        try:
            lines = _access_lines(session.data["t"], time.time(), 1)
        finally:
            _current.reset(token)
        line = lines[-1] if lines else ""
        if line and line != last:
            last = line
            yield f"data: {line}\n\n"
        time.sleep(1)


def target_status() -> dict:
    """What a client hitting rcadp-target:8080 would experience right now."""
    t = _target()
    if not _nginx_running(t):
        return {"up": False, "code": 502, "reason": "Connection refused",
                "detail": "Nothing is listening on port 8080 — nginx is not running."}
    if _blocked(t):
        return {"up": False, "code": 504, "reason": "Connection timed out",
                "detail": "Packets to port 8080 are being silently dropped by iptables."}
    return {"up": True, "code": 200, "reason": "OK", "detail": "nginx is serving requests."}
