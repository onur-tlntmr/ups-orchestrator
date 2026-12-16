#!/usr/bin/env python3

import os
import socket
import sys
import time
import signal
import logging
import logging.handlers
import requests
from pydbus import SystemBus
from gi.repository import Gio, GLib

# Add current directory to path for config import
sys.path.append(os.path.dirname(os.path.abspath(__file__)))

try:
    from config import (
        SERVER_BASE,
        UPS_DEVICE_ID,
        SHARED_TOKEN,
        REQUEST_TIMEOUT_FAST,
        REQUEST_TIMEOUT_NORMAL,
        NETWORK_WAIT_TIMEOUT,
    )
except ImportError:
    SERVER_BASE = os.environ.get("UPS_SERVER_BASE", "http://192.168.50.10:8787")
    UPS_DEVICE_ID = os.environ.get("UPS_DEVICE_ID", "server-ups")
    SHARED_TOKEN = os.environ.get("UPS_SHARED_TOKEN", "change-me-secret-token")
    REQUEST_TIMEOUT_FAST = int(os.environ.get("UPS_REQUEST_TIMEOUT_FAST", 2))
    REQUEST_TIMEOUT_NORMAL = int(os.environ.get("UPS_REQUEST_TIMEOUT_NORMAL", 5))
    NETWORK_WAIT_TIMEOUT = int(os.environ.get("UPS_NETWORK_WAIT_TIMEOUT", 5))

# Setup logging
logging.basicConfig(
    level=logging.INFO,
    format="[power-agent] %(levelname)s: %(message)s",
    handlers=[logging.StreamHandler()],
)
logger = logging.getLogger(__name__)

class PowerAgent:
    def __init__(self):
        try:
            self.bus = SystemBus()
            self.login1 = self.bus.get(
                "org.freedesktop.login1", "/org/freedesktop/login1"
            )
        except Exception as e:
            logger.error(f"Failed to connect to DBus: {e}")
            sys.exit(1)

        self.loop = GLib.MainLoop()
        self.inhibit_fd = None
        self._stopping = False  # SIGTERM/SIGINT received
        self._shutting_down = False  # between PrepareForShutdown true and false
        self._wake_source = None  # GLib source id of the pending wake-up
        self.hostname = socket.gethostname()
        self._state_url = f"{SERVER_BASE}/api/ups/{UPS_DEVICE_ID}/desktop/update-state"
        self._headers = {"X-UPS-Token": SHARED_TOKEN}

    def _send_state(self, state: str, timeout_sec: int = 5, retries: int = 3) -> bool:
        """Sends machine state to the orchestrator server."""
        payload = {
            "hostname": self.hostname,
            "status": state,
            "user_active": True,
            "source": "desktop-power-agent",
        }

        for attempt in range(retries):
            # A signal handler runs between (and inside) the attempts. Once it has
            # sent 'offline', 'online' is no longer true.
            if state == "online" and self._stopping:
                return False
            try:
                logger.info(f"Sending state '{state}' for {self.hostname} to {self._state_url}")
                resp = requests.post(
                    self._state_url, headers=self._headers, json=payload, timeout=timeout_sec
                )
                resp.raise_for_status()
                logger.info("Successfully updated state")
                if state == "online" and self._stopping:
                    # This request was in flight when handle_signal sent 'offline'
                    # and may have reached the server after it.
                    self._send_state("offline", timeout_sec=REQUEST_TIMEOUT_FAST, retries=1)
                return True
            except Exception as e:
                logger.error(
                    f"Failed to update state: {e}"
                )
                if attempt < retries - 1:
                    time.sleep(1)
        return False

    def take_delay_lock(self) -> None:
        if self.inhibit_fd is not None:
            self.release_delay_lock()

        try:
            # Not through pydbus: for an fd ('h') reply it returns only the fd's
            # index in the message and drops the fd itself, so logind releases the
            # lock at once (and we would later close fd 0, i.e. stdin).
            reply, fds = self.bus.con.call_with_unix_fd_list_sync(
                "org.freedesktop.login1",
                "/org/freedesktop/login1",
                "org.freedesktop.login1.Manager",
                "Inhibit",
                GLib.Variant("(ssss)", (
                    "sleep:shutdown",
                    "ups-orchestrator",
                    "Run state updates before sleep/shutdown",
                    "delay",
                )),
                GLib.VariantType("(h)"),
                Gio.DBusCallFlags.NONE,
                -1,
                None,
                None,
            )
            # steal_fds() hands the fd over; get() would return a dup and leave the
            # list's own copy holding the lock until the list is garbage-collected.
            self.inhibit_fd = fds.steal_fds()[reply.unpack()[0]]
            logger.info(f"Delay inhibitor acquired, fd={self.inhibit_fd}")
        except Exception as e:
            logger.error(f"Failed to acquire inhibitor: {e}")

    def release_delay_lock(self) -> None:
        if self.inhibit_fd is not None:
            try:
                os.close(self.inhibit_fd)
                logger.info("Delay inhibitor released")
            except OSError as e:
                logger.warning(f"Failed to close inhibitor fd: {e}")
            finally:
                self.inhibit_fd = None

    def on_prepare_for_sleep(self, sleeping: bool) -> None:
        logger.info(f"PrepareForSleep received: {sleeping}")

        self._cancel_wake()
        if sleeping:
            self._send_state("suspended", timeout_sec=REQUEST_TIMEOUT_FAST)
            self.release_delay_lock()
        else:
            logger.info("System woke up, waiting for network...")
            # Not time.sleep(): that blocks the main loop, so PrepareForShutdown would
            # wait and a SIGTERM would not stop the 'online' below from being sent.
            self._wake_source = GLib.timeout_add_seconds(NETWORK_WAIT_TIMEOUT, self._on_wake)

    def _cancel_wake(self) -> None:
        source, self._wake_source = self._wake_source, None
        if source is not None:
            GLib.source_remove(source)

    def _on_wake(self) -> bool:
        """Runs once, NETWORK_WAIT_TIMEOUT seconds after the system woke up."""
        self._wake_source = None  # GLib removes the source when this returns
        # _stopping last: a SIGTERM may arrive while logind is being asked.
        if self._system_is_shutting_down() or self._stopping:
            logger.info("Going down, not reporting 'online'")
        else:
            self.take_delay_lock()
            self._send_state("online", timeout_sec=REQUEST_TIMEOUT_NORMAL, retries=5)
        return GLib.SOURCE_REMOVE

    def _system_is_shutting_down(self) -> bool:
        if self._shutting_down:
            return True
        try:
            # logind may know before its PrepareForShutdown signal gets here.
            return bool(self.login1.PreparingForShutdown)
        except Exception as e:
            logger.warning(f"Failed to read PreparingForShutdown: {e}")
            return False

    def on_prepare_for_shutdown(self, shutting_down: bool) -> None:
        logger.info(f"PrepareForShutdown received: {shutting_down}")

        # A pending wake-up stays scheduled: it checks this flag when it is due, and
        # still has to report 'online' if the shutdown is cancelled before that.
        self._shutting_down = shutting_down
        if shutting_down:
            # We must be quick here
            self._send_state("shutting_down", timeout_sec=REQUEST_TIMEOUT_FAST, retries=1)
            self.release_delay_lock()
        else:
            self.take_delay_lock()

    def handle_signal(self, signum, frame):
        logger.info(f"Received signal {signum}, shutting down agent...")
        self._stopping = True
        self._cancel_wake()
        self._send_state("offline", timeout_sec=REQUEST_TIMEOUT_FAST, retries=1)
        self.release_delay_lock()
        self.loop.quit()

    def run(self) -> None:
        # Register signal handlers
        signal.signal(signal.SIGTERM, self.handle_signal)
        signal.signal(signal.SIGINT, self.handle_signal)

        self.take_delay_lock()
        self._send_state("online", timeout_sec=REQUEST_TIMEOUT_NORMAL)

        self.bus.subscribe(
            iface="org.freedesktop.login1.Manager",
            signal="PrepareForSleep",
            signal_fired=lambda sender,
            obj,
            iface,
            signal,
            params: self.on_prepare_for_sleep(bool(params[0])),
        )

        self.bus.subscribe(
            iface="org.freedesktop.login1.Manager",
            signal="PrepareForShutdown",
            signal_fired=lambda sender,
            obj,
            iface,
            signal,
            params: self.on_prepare_for_shutdown(bool(params[0])),
        )

        logger.info("Power agent started")
        try:
            # A signal during the startup above has called quit() already, which does
            # nothing to a loop that is not running yet.
            if not self._stopping:
                self.loop.run()
        except Exception as e:
            logger.error(f"Main loop error: {e}")
        finally:
            self.release_delay_lock()


if __name__ == "__main__":
    agent = PowerAgent()
    agent.run()
