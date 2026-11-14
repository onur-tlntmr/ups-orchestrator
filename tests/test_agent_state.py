"""The desktop agent's /state must follow logind, not always say 'online'.

2026-11-12: the desktop began suspending at 11:13:15 and the power agent reported
'suspended'. At ONBATT (8 s later, sleep still in progress) the server fetched
/state live, got the hard-coded 'online', overwrote 'suspended' and went down the
prompt path instead of the suspend path — no Wake-on-LAN, the critical_shutdown
went to a sleeping desktop, and its UPS was cut while it slept.
"""
import importlib.util
import sys
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
import requests

ROOT = Path(__file__).resolve().parents[1]
DESKTOP_APP = ROOT / "desktop" / "app"
TOKEN = "agent-test-token"


@pytest.fixture
def agent(monkeypatch):
    """desktop/app/agent.py loaded by path, with desktop/app's `config` and `ui`
    in front of server/app's for the import only."""
    monkeypatch.setenv("UPS_SHARED_TOKEN", TOKEN)
    saved = {m: sys.modules.pop(m) for m in ("config", "ui") if m in sys.modules}
    sys.path.insert(0, str(DESKTOP_APP))
    try:
        spec = importlib.util.spec_from_file_location("desktop_agent", DESKTOP_APP / "agent.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        sys.path.remove(str(DESKTOP_APP))
        for m in ("config", "ui"):
            sys.modules.pop(m, None)
        sys.modules.update(saved)
    return mod


@pytest.fixture
def state_of(agent, monkeypatch):
    """GET /state from the agent's real handler, with logind replaced by a fake."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), agent.LocalHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def get(logind):
        monkeypatch.setattr(agent, "_logind", lambda: logind, raising=False)
        resp = requests.get(f"http://127.0.0.1:{server.server_port}/state",
                            headers={"X-UPS-Token": TOKEN}, timeout=5)
        return resp.json()["status"]

    yield get
    server.shutdown()


class Logind:
    def __init__(self, sleep=False, shutdown=False):
        self.PreparingForSleep = sleep
        self.PreparingForShutdown = shutdown


def test_state_is_suspended_while_going_to_sleep(state_of):
    assert state_of(Logind(sleep=True)) == "suspended"


def test_state_is_shutting_down_while_shutting_down(state_of):
    assert state_of(Logind(shutdown=True)) == "shutting_down"


def test_state_is_online_otherwise(state_of):
    assert state_of(Logind()) == "online"


def test_state_is_online_when_logind_is_unreachable(state_of):
    assert state_of(None) == "online"
