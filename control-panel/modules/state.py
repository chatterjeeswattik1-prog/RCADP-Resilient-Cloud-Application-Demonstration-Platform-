"""
modules/state.py
Server-side state for simulation and recovery tracking.
Lives in memory — survives for the duration of the server process.
In demo mode (serverless) the store lives in the visitor's demo session
instead, because serverless instances do not share memory between requests.
"""
import copy
import threading

from modules import demo
from modules.demo import DEMO_MODE

_lock  = threading.Lock()
_global_store = {
    "active_simulation": None,   # "cpu" | "memory" | "disk" | "network" | None
    "simulation_message": "",
    "recovery": {
        # keyed by scenario, each holds completed steps and their outputs
        # e.g. "cpu": {"diagnose": {...}, "step1": {...}}
    }
}


def _store() -> dict:
    if DEMO_MODE:
        session = demo.current_session()
        if session is not None:
            return session.data["app"]
    return _global_store


def _changed():
    if DEMO_MODE:
        demo.mark_dirty()


def get_state() -> dict:
    with _lock:
        return copy.deepcopy(_store())


def set_simulation(scenario: str, message: str):
    with _lock:
        store = _store()
        store["active_simulation"]  = scenario
        store["simulation_message"] = message
        # Clear previous recovery state for this scenario
        store["recovery"][scenario] = {}
        _changed()


def clear_simulation():
    with _lock:
        store = _store()
        store["active_simulation"]  = None
        store["simulation_message"] = ""
        _changed()


def set_recovery_step(scenario: str, step: str, result: dict):
    with _lock:
        store = _store()
        if scenario not in store["recovery"]:
            store["recovery"][scenario] = {}
        store["recovery"][scenario][step] = result
        _changed()


def auto_clear_if_done(check_fn):
    """
    Call with a function that returns True if the simulation is still running.
    If it returns False, clear the simulation state automatically.
    """
    with _lock:
        if _store()["active_simulation"] is None:
            return
    still_running = check_fn()
    if not still_running:
        clear_simulation()


def get_recovery_state(scenario: str) -> dict:
    with _lock:
        return copy.deepcopy(_store()["recovery"].get(scenario, {}))
