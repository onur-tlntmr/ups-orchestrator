"""The power agent must not report 'online' while the desktop goes down.

After a wake-up it used to wait for the network with time.sleep() on the GLib main
loop thread. PrepareForShutdown stayed in the queue for that time, and a SIGTERM sent
'offline' from inside the sleep, after which the wake-up went on and sent 'online'.
The server takes 'shutting_down'/'offline' as the proof that the desktop goes down.

Everything outside the module is fake (D-Bus, GLib, HTTP, clock), so these tests need
neither gi nor pydbus and never wait.
"""

import importlib.util
import logging
import os
import signal
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
NETWORK_WAIT = 5
LONG_AFTER = 100


class FakeTime:
    """One clock for time.sleep() and the GLib main loop, both on the main thread.

    As in the real process, a POSIX signal interrupts a sleep, which then goes on
    (PEP 475), while timeouts and D-Bus signals have to wait for the loop.
    """

    def __init__(self):
        self.now = 0
        self.timeouts = {}  # source id -> (due, interval, callback)
        self._events = []   # (due, is_posix_signal, callback)
        self._last_id = 0

    def at(self, due, callback, posix_signal=False):
        self._events.append((due, posix_signal, callback))

    def sleep(self, seconds):
        end = self.now + seconds
        while due := [e for e in self._events if e[1] and e[0] <= end]:
            self._fire(min(due, key=lambda e: e[0]))
        self.now = max(self.now, end)

    def run_loop(self, until=LONG_AFTER, stopped=lambda: False):
        while not stopped():
            event = min(self._events, key=lambda e: e[0], default=None)
            source = min(self.timeouts, key=lambda i: self.timeouts[i][0], default=None)
            if source is not None and (event is None or self.timeouts[source][0] < event[0]):
                if self.timeouts[source][0] > until:
                    return
                self._dispatch(source)
            elif event is not None and event[0] <= until:
                self._fire(event)
            else:
                return

    def _fire(self, event):
        self._events.remove(event)
        self.now = max(self.now, event[0])
        event[2]()

    def _dispatch(self, source):
        due, interval, callback = self.timeouts.pop(source)
        self.now = max(self.now, due)
        if callback():
            self.timeouts[source] = (self.now + interval, interval, callback)

    def timeout_add_seconds(self, interval, callback):
        self._last_id += 1
        self.timeouts[self._last_id] = (self.now + interval, interval, callback)
        return self._last_id

    def source_remove(self, source):
        # The real GLib only logs a critical warning here.
        assert source in self.timeouts, f"Source ID {source} was not found"
        del self.timeouts[source]


class FakeLoop:
    """Like GLib.MainLoop, quit() has no effect on a loop that does not run yet."""

    def __init__(self, time):
        self._time = time
        self._running = False
        self.entered = False

    def run(self):
        self.entered = self._running = True
        self._time.run_loop(stopped=lambda: not self._running)

    def quit(self):
        self._running = False


class FakeLogind:
    def __init__(self):
        self.read_preparing_for_shutdown = lambda: False

    @property
    def PreparingForShutdown(self):
        return self.read_preparing_for_shutdown()


class Harness:
    """A PowerAgent in a fake world. `log` has what left the agent, in order: "lock" for
    a delay lock request, else a state (mocked: when sent; real: when the server
    handled it)."""

    def __init__(self):
        self.time = FakeTime()
        self.logind = FakeLogind()
        self.log = []
        self.sent = []      # details of every state of `log`
        self.requests = []
        self.online_outcomes = []  # True/False per 'online' request; True when used up
        self.online_latency = 0
        self.posix_handlers = {}
        self.dbus_handlers = {}
        self.agent = None

    # --- the fake world ---

    def inhibit(self, *args):
        self.log.append("lock")
        fd = os.open(os.devnull, os.O_RDONLY)
        return SimpleNamespace(unpack=lambda: (0,)), SimpleNamespace(steal_fds=lambda: [fd])

    def subscribe(self, iface, signal, signal_fired):
        self.dbus_handlers[signal] = signal_fired

    def post(self, url, headers, json, timeout):
        state = json["status"]
        self.requests.append(SimpleNamespace(
            url=url, headers=headers, json=json, timeout=timeout))
        ok = True
        if state == "online":
            ok = self.online_outcomes.pop(0) if self.online_outcomes else True
            self.time.sleep(self.online_latency)
        self._record(state)

        def raise_for_status():
            if not ok:
                raise OSError("503 Service Unavailable")
        return SimpleNamespace(raise_for_status=raise_for_status)

    def mock_send_state(self):
        def send(state, timeout_sec=5, retries=3):
            self._record(state, timeout_sec=timeout_sec, retries=retries)
            return True
        self.agent._send_state = send

    def _record(self, state, **details):
        self.log.append(state)
        self.sent.append(SimpleNamespace(
            state=state, at=self.time.now, lock_held=self.agent.inhibit_fd is not None,
            pending_timeouts=len(self.time.timeouts), **details))

    # --- what happens to the desktop ---

    def sleep_signal(self, at, sleeping):
        self.time.at(at, lambda: self.agent.on_prepare_for_sleep(sleeping))

    def shutdown_signal(self, at, shutting_down):
        self.time.at(at, lambda: self.agent.on_prepare_for_shutdown(shutting_down))

    def sigterm(self, at):
        self.time.at(at, lambda: self.agent.handle_signal(signal.SIGTERM, None),
                     posix_signal=True)


@pytest.fixture
def h(monkeypatch):
    h = Harness()
    glib = SimpleNamespace(
        MainLoop=lambda: FakeLoop(h.time),
        timeout_add_seconds=h.time.timeout_add_seconds,
        source_remove=h.time.source_remove,
        SOURCE_REMOVE=False,
        SOURCE_CONTINUE=True,
        Variant=lambda *a: a,
        VariantType=lambda *a: a,
    )
    repository = SimpleNamespace(
        GLib=glib, Gio=SimpleNamespace(DBusCallFlags=SimpleNamespace(NONE=0)))
    bus = SimpleNamespace(
        con=SimpleNamespace(call_with_unix_fd_list_sync=h.inhibit),
        get=lambda *a: h.logind,
        subscribe=h.subscribe,
    )
    for name, module in {
        "gi": SimpleNamespace(repository=repository),
        "gi.repository": repository,
        "pydbus": SimpleNamespace(SystemBus=lambda: bus),
        "requests": SimpleNamespace(post=h.post),
        # Not the real one: server/app's creates directories, desktop/app's reads .env.
        "config": SimpleNamespace(
            SERVER_BASE="http://server.test", UPS_DEVICE_ID="test-ups", SHARED_TOKEN="token",
            REQUEST_TIMEOUT_FAST=2, REQUEST_TIMEOUT_NORMAL=4,
            NETWORK_WAIT_TIMEOUT=NETWORK_WAIT),
    }.items():
        monkeypatch.setitem(sys.modules, name, module)
    # The module appends to sys.path and configures the root logger.
    monkeypatch.setattr(sys, "path", list(sys.path))
    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", list(root.handlers))
    monkeypatch.setattr(root, "level", root.level)

    # By path, as in test_power_agent_inhibitor.py.
    spec = importlib.util.spec_from_file_location(
        "power_agent", ROOT / "desktop" / "app" / "power_agent.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    # Replaced in the module only, so the test process keeps its own.
    mod.time = SimpleNamespace(sleep=h.time.sleep)
    mod.signal = SimpleNamespace(
        SIGTERM=signal.SIGTERM, SIGINT=signal.SIGINT, signal=h.posix_handlers.__setitem__)
    mod.socket = SimpleNamespace(gethostname=lambda: "test-desktop")

    h.agent = mod.PowerAgent()
    yield h
    h.agent.release_delay_lock()


# --- going down during the network wait ---

def test_sigterm_during_network_wait_sends_only_offline(h):
    h.mock_send_state()
    h.sleep_signal(at=0, sleeping=False)
    h.sigterm(at=2)

    h.time.run_loop()

    assert h.log == ["offline"]
    assert h.sent[0].pending_timeouts == 0
    assert h.agent.inhibit_fd is None


def test_shutdown_during_network_wait_sends_only_shutting_down(h):
    h.mock_send_state()
    h.sleep_signal(at=0, sleeping=False)
    h.shutdown_signal(at=2, shutting_down=True)

    h.time.run_loop()

    # Exactly this: the old code sent 'online' first and 'shutting_down' late.
    assert h.log == ["shutting_down"]
    assert h.sent[0].at == 2
    assert h.agent.inhibit_fd is None


def test_sleep_during_network_wait_sends_only_suspended(h):
    h.mock_send_state()
    h.sleep_signal(at=0, sleeping=False)
    h.sleep_signal(at=2, sleeping=True)

    h.time.run_loop()

    assert h.log == ["suspended"]
    assert h.sent[0].at == 2
    assert h.agent.inhibit_fd is None


def test_shutdown_known_to_logind_only_stops_the_wake_up(h):
    h.mock_send_state()
    h.logind.read_preparing_for_shutdown = lambda: True
    h.sleep_signal(at=0, sleeping=False)

    h.time.run_loop()

    assert h.log == []


def test_sigterm_while_logind_is_asked_stops_the_wake_up(h):
    h.mock_send_state()

    def sigterm_during_read():
        h.agent.handle_signal(signal.SIGTERM, None)
        return False
    h.logind.read_preparing_for_shutdown = sigterm_during_read
    h.sleep_signal(at=0, sleeping=False)

    h.time.run_loop()

    assert h.log == ["offline"]


# --- a wake-up that has to go through ---

def test_wake_up_takes_the_lock_then_sends_online(h):
    h.mock_send_state()
    h.sleep_signal(at=0, sleeping=False)

    h.time.run_loop()

    assert h.log == ["lock", "online"]
    online = h.sent[0]
    assert (online.at, online.timeout_sec, online.retries) == (NETWORK_WAIT, 4, 5)
    assert h.agent.inhibit_fd is not None


def test_unreadable_logind_property_is_logged_and_does_not_stop_the_wake_up(h, caplog):
    h.mock_send_state()

    def fail():
        raise OSError("NameHasNoOwner")
    h.logind.read_preparing_for_shutdown = fail
    h.sleep_signal(at=0, sleeping=False)

    h.time.run_loop()

    assert h.log == ["lock", "online"]
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "PreparingForShutdown" in warnings[0] and "NameHasNoOwner" in warnings[0]


def test_cancelled_shutdown_takes_the_lock_again_and_keeps_the_wake_up(h):
    h.mock_send_state()
    h.sleep_signal(at=0, sleeping=False)
    h.shutdown_signal(at=1, shutting_down=True)
    h.shutdown_signal(at=2, shutting_down=False)

    h.time.run_loop(until=2)
    assert h.log == ["shutting_down", "lock"]
    assert h.agent.inhibit_fd is not None

    h.time.run_loop()
    assert h.log == ["shutting_down", "lock", "lock", "online"]
    assert h.sent[-1].at == NETWORK_WAIT


# --- at most one pending wake-up; a GLib source is never removed twice ---

def test_second_wake_up_replaces_the_pending_one(h):
    h.mock_send_state()
    h.sleep_signal(at=0, sleeping=False)
    h.sleep_signal(at=2, sleeping=False)

    h.time.run_loop()

    assert h.log == ["lock", "online"]
    assert h.sent[0].at == 2 + NETWORK_WAIT


def test_finished_wake_up_is_not_removed_again(h):
    h.mock_send_state()
    h.sleep_signal(at=0, sleeping=False)
    h.sleep_signal(at=10, sleeping=True)
    h.sigterm(at=11)

    h.time.run_loop()

    assert h.log == ["lock", "online", "suspended", "offline"]


def test_cancelled_wake_up_is_not_removed_again(h):
    h.mock_send_state()
    h.sleep_signal(at=0, sleeping=False)
    h.sleep_signal(at=1, sleeping=True)
    h.sigterm(at=2)

    h.time.run_loop()

    assert h.log == ["suspended", "offline"]


# --- SIGTERM while 'online' is being sent (real _send_state) ---

def test_sigterm_between_online_retries_stops_them(h):
    h.online_outcomes = [False, False]
    h.sleep_signal(at=0, sleeping=False)
    h.sigterm(at=NETWORK_WAIT + 1.5)  # in the pause after the second attempt

    h.time.run_loop()

    assert h.log == ["lock", "online", "online", "offline"]


def test_offline_is_repeated_after_an_online_that_was_in_flight(h):
    h.online_latency = 1
    h.sleep_signal(at=0, sleeping=False)
    h.sigterm(at=NETWORK_WAIT + 0.5)

    h.time.run_loop()

    assert h.log == ["lock", "offline", "online", "offline"]


def test_offline_is_not_repeated_if_the_online_in_flight_failed(h):
    h.online_latency = 1
    h.online_outcomes = [False]
    h.sleep_signal(at=0, sleeping=False)
    h.sigterm(at=NETWORK_WAIT + 0.5)

    h.time.run_loop()

    assert h.log == ["lock", "offline", "online"]


def test_sigterm_during_startup_ends_the_agent(h):
    h.online_outcomes = [False]
    h.time.at(0.5, lambda: h.posix_handlers[signal.SIGTERM](signal.SIGTERM, None),
              posix_signal=True)

    h.agent.run()

    assert not h.agent.loop.entered  # quit() came too early to stop it
    assert h.log == ["lock", "online", "offline"]
    assert h.agent.inhibit_fd is None


# --- behaviour that must stay ---

def test_run_reports_every_phase_in_order(h):
    def dbus(at, name, value):
        h.time.at(at, lambda: h.dbus_handlers[name](None, None, None, None, (value,)))

    dbus(10, "PrepareForSleep", True)
    dbus(20, "PrepareForSleep", False)
    dbus(30, "PrepareForShutdown", True)
    h.time.at(31, lambda: h.posix_handlers[signal.SIGTERM](signal.SIGTERM, None),
              posix_signal=True)

    h.agent.run()

    assert h.log == ["lock", "online", "suspended", "lock", "online", "shutting_down", "offline"]
    assert [s.at for s in h.sent] == [0, 10, 20 + NETWORK_WAIT, 30, 31]
    assert h.time.now == 31
    assert h.agent.inhibit_fd is None


@pytest.mark.parametrize("state, go_down", [
    ("suspended", lambda a: a.on_prepare_for_sleep(True)),
    ("shutting_down", lambda a: a.on_prepare_for_shutdown(True)),
    ("offline", lambda a: a.handle_signal(signal.SIGTERM, None)),
])
def test_lock_is_released_only_after_the_state_is_sent(h, state, go_down):
    h.mock_send_state()
    h.agent.take_delay_lock()

    go_down(h.agent)

    assert h.log == ["lock", state]
    assert h.sent[0].lock_held
    assert h.agent.inhibit_fd is None


def test_shutting_down_is_tried_once(h):
    h.mock_send_state()

    h.agent.on_prepare_for_shutdown(True)

    assert (h.sent[0].timeout_sec, h.sent[0].retries) == (2, 1)


def test_request_format(h):
    h.sleep_signal(at=0, sleeping=False)

    h.time.run_loop()

    assert [vars(r) for r in h.requests] == [{
        "url": "http://server.test/api/ups/test-ups/desktop/update-state",
        "headers": {"X-UPS-Token": "token"},
        "json": {
            "hostname": "test-desktop",
            "status": "online",
            "user_active": True,
            "source": "desktop-power-agent",
        },
        "timeout": 4,
    }]
