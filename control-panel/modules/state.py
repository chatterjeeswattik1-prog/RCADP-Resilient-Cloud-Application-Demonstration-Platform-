"""
modules/state.py
Server-side state for simulation and recovery tracking.
Lives in memory — survives for the duration of the server process.
In a deployed environment, swap _store for a Redis or SQLite backend.
"""
import threading
from typing import Any

_lock  = threading.Lock()
_store = {
    "active_simulation": None,   # "cpu" | "memory" | "disk" | "network" | None
    "simulation_message": "",
    "recovery": {
        # keyed by scenario, each holds completed steps and their outputs
        # e.g. "cpu": {"diagnose": {...}, "step1": {...}}
    }
}


def get_state() -> dict:
    with _lock:
        import copy
        return copy.deepcopy(_store)


def set_simulation(scenario: str, message: str):
    with _lock:
        _store["active_simulation"]  = scenario
        _store["simulation_message"] = message
        # Clear previous recovery state for this scenario
        _store["recovery"][scenario] = {}


def clear_simulation():
    with _lock:
        _store["active_simulation"]  = None
        _store["simulation_message"] = ""


def set_recovery_step(scenario: str, step: str, result: dict):
    with _lock:
        if scenario not in _store["recovery"]:
            _store["recovery"][scenario] = {}
        _store["recovery"][scenario][step] = result


def auto_clear_if_done(check_fn):
    """
    Call with a function that returns True if the simulation is still running.
    If it returns False, clear the simulation state automatically.
    """
    with _lock:
        if _store["active_simulation"] is None:
            return
    still_running = check_fn()
    if not still_running:
        clear_simulation()


def get_recovery_state(scenario: str) -> dict:
    with _lock:
        import copy
        return copy.deepcopy(_store["recovery"].get(scenario, {}))
