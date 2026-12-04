import time
import logging
from modules import demo
from modules.demo import DEMO_MODE
from modules.executor import run

logger = logging.getLogger(__name__)

NGINX_ACCESS_LOG = "/tmp/nginx_access.log"
NGINX_ERROR_LOG  = "/tmp/nginx_error.log"


def get_recent_logs(lines: int = 50) -> dict:
    access = run(f"tail -n {lines} {NGINX_ACCESS_LOG} 2>/dev/null || echo '[Log file not found or empty]'")
    error  = run(f"tail -n {lines} {NGINX_ERROR_LOG}  2>/dev/null || echo '[Log file not found or empty]'")
    dmesg  = run("dmesg | tail -n 30")
    return {
        "access": access["stdout"].splitlines(),
        "error":  error["stdout"].splitlines(),
        "dmesg":  dmesg["stdout"].splitlines()
    }


def stream_nginx_log(session=None):
    if DEMO_MODE:
        yield from demo.stream_access_log(session)
        return
    last_line = ""
    while True:
        result = run(f"tail -n 1 {NGINX_ACCESS_LOG} 2>/dev/null || true")
        line = result["stdout"].strip()
        if line and line != last_line:
            last_line = line
            yield f"data: {line}\n\n"
        time.sleep(1)
