import logging
import httpx

from modules import demo
from modules.demo import DEMO_MODE

logger   = logging.getLogger(__name__)
TARGET   = "rcadp-target"

def _http() -> httpx.Client:
    transport = httpx.HTTPTransport(uds="/run/podman/podman.sock")
    return httpx.Client(transport=transport, base_url="http://d")


def _strip_mux(raw: bytes) -> str:
    """
    Podman exec output is framed with Docker/Podman stream multiplexing headers.
    Each frame: [stream_type(1)] [0x00 x3] [size(4 big-endian)] [payload]
    We strip all 8-byte headers and decode the remaining payload as UTF-8.
    """
    out   = []
    pos   = 0
    while pos < len(raw):
        # Need at least 8 bytes for a header
        if pos + 8 > len(raw):
            # Remainder is raw text (no more headers)
            out.append(raw[pos:].decode("utf-8", errors="replace"))
            break
        # Check if this looks like a mux header:
        # byte 0: stream type (0=stdin,1=stdout,2=stderr) — must be 0-2
        # bytes 1-3: must be 0x00
        if raw[pos] in (0, 1, 2) and raw[pos+1:pos+4] == b'\x00\x00\x00':
            size = int.from_bytes(raw[pos+4:pos+8], 'big')
            pos += 8
            payload = raw[pos:pos+size]
            out.append(payload.decode("utf-8", errors="replace"))
            pos += size
        else:
            # Not a mux header — decode from here as plain text
            out.append(raw[pos:].decode("utf-8", errors="replace"))
            break
    return "".join(out).strip()


def run(command: str, timeout: int = 10) -> dict:
    logger.info("EXEC [%s]: %s", TARGET, command)
    if DEMO_MODE:
        return demo.execute(command)
    try:
        with _http() as client:
            # Create exec session
            r = client.post(
                f"/v4.0.0/libpod/containers/{TARGET}/exec",
                json={
                    "AttachStderr": True,
                    "AttachStdout": True,
                    "Cmd":          ["bash", "-c", command],
                }
            )
            if r.status_code != 201:
                return {"success": False, "stdout": "", "stderr": r.text,
                        "returncode": -1, "command": command}

            exec_id = r.json()["Id"]

            # Start exec — read raw bytes so we can strip mux headers
            r2 = client.post(
                f"/v4.0.0/libpod/exec/{exec_id}/start",
                json={"Detach": False},
                timeout=timeout
            )
            stdout = _strip_mux(r2.content) if r2.status_code == 200 else ""

            # Inspect for exit code
            r3        = client.get(f"/v4.0.0/libpod/exec/{exec_id}/json")
            exit_code = r3.json().get("ExitCode", 0) if r3.status_code == 200 else 0

            return {
                "success":    exit_code == 0,
                "stdout":     stdout,
                "stderr":     "",
                "returncode": exit_code,
                "command":    command
            }
    except Exception as e:
        logger.error("Executor error: %s", str(e))
        return {"success": False, "stdout": "", "stderr": str(e),
                "returncode": -1, "command": command}


def run_background(command: str) -> dict:
    escaped = command.replace("'", "'\\''")
    result  = run(f"echo '{escaped}' > /tmp/cmd", timeout=5)
    logger.info("Background command queued: %s", command)
    return result
