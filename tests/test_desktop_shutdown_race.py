"""Replay of the 2026-11-14 outage: the desktop's prompt timed out, the desktop
started shutting down (logind PrepareForShutdown → power agent reports
'shutting_down'), and the server ran `upsmon -c fsd` one second later. NUT then
powered off both UPSes at the end of the server's shutdown while the desktop was
still ~45 s into its own shutdown (a flatpak held the user manager's stop timeout).

'shutting_down' only says the desktop's shutdown has *started*. The server must
not cut power (fsd → NUT kills both UPSes) until the desktop is actually off,
i.e. stops answering ping.
"""
import sys

import pytest

# The desktop's shutdown took 46 s that day (PrepareForShutdown 15:32:14 →
# last journal line 15:33:00); normal ones take 3–10 s.
DESKTOP_SHUTDOWN = 46


@pytest.fixture
def clock(api, monkeypatch):
    """Fake clock: time.sleep advances it. The desktop answers ping until it has
    been shutting down for DESKTOP_SHUTDOWN seconds (`off_at`, set by the test)."""
    # The module `api` freshly imported, not one imported at collection time.
    ups_context = sys.modules["ups_context"]
    t = {"now": 1_794_659_505, "off_at": None}
    monkeypatch.setattr(ups_context, "now_ts", lambda: t["now"])
    monkeypatch.setattr(ups_context.time, "sleep", lambda s: t.__setitem__("now", t["now"] + max(int(s), 1)))
    for ctx in (api.primary, api.observer):
        monkeypatch.setattr(ctx, "_self_shutdown", lambda: api.calls.append(("fsd", t["now"])))
        monkeypatch.setattr(ctx, "_power_off_ups", lambda: api.calls.append(("upscmd", t["now"])) or True)
        monkeypatch.setattr(ctx, "desktop_answers_ping",
                            lambda: t["off_at"] is None or t["now"] < t["off_at"])
    return t


def _desktop_reports(api, status):
    api.client.post(
        "/api/ups/server-ups/desktop/update-state",
        headers=api.headers,
        json={"hostname": "desktop", "status": status, "source": "desktop-power-agent"},
    )


def _first(api, name):
    hits = [c[1] for c in api.calls if c[0] == name]
    assert hits, f"{name} never ran: {api.calls}"
    return hits[0]


def _onbatt_with_desktop_online(api, clock):
    api.desktop_replies = [{"status": "online"}]
    api.client.post("/api/ups/server-ups/event", headers=api.headers, json={"event": "ONBATT"})
    assert ("push", "ups_state") in api.calls


def test_prompt_timeout_shutdown_waits_until_desktop_is_off(api, clock):
    _onbatt_with_desktop_online(api, clock)

    clock["now"] += 30  # zenity --timeout 30 → default 'shutdown' → systemctl poweroff
    started = clock["now"]
    clock["off_at"] = started + DESKTOP_SHUTDOWN
    _desktop_reports(api, "shutting_down")

    after = _first(api, "fsd") - started
    assert after >= DESKTOP_SHUTDOWN, (
        f"server ran fsd {after}s after the desktop *started* shutting down; "
        f"the desktop needed {DESKTOP_SHUTDOWN}s"
    )


def test_critical_shutdown_waits_until_desktop_is_off(api, clock, monkeypatch):
    _onbatt_with_desktop_online(api, clock)
    clock["now"] += 180  # nobody answered the prompt: phase deadline
    started = clock["now"]
    clock["off_at"] = started + DESKTOP_SHUTDOWN  # the fake obeys critical_shutdown at once

    api.primary._execute_phase_action(reason="phase_deadline")

    assert ("push", "critical_shutdown") in api.calls
    assert _first(api, "fsd") - started >= DESKTOP_SHUTDOWN


def test_low_battery_does_not_wait_for_the_desktop(api, clock, monkeypatch):
    _onbatt_with_desktop_online(api, clock)
    started = clock["now"]
    clock["off_at"] = started + 10_000  # desktop hangs while shutting down
    monkeypatch.setattr(api.primary, "read_ups_status", lambda: "OB LB")

    _desktop_reports(api, "shutting_down")

    assert _first(api, "fsd") - started < 5


def test_wait_for_desktop_power_off_is_capped(api, clock):
    _onbatt_with_desktop_online(api, clock)
    started = clock["now"]
    clock["off_at"] = started + 10_000  # desktop never goes quiet

    _desktop_reports(api, "shutting_down")

    cap = api.primary.device.timing.desktop_poweroff_max_wait
    assert cap <= _first(api, "fsd") - started < cap + 10


def test_power_restored_while_waiting_aborts_fsd(api, clock, monkeypatch):
    _onbatt_with_desktop_online(api, clock)
    clock["off_at"] = clock["now"] + DESKTOP_SHUTDOWN
    real_ping = api.primary.desktop_answers_ping

    def ping_then_restore():
        api.primary._reset_to_idle("power_restored")
        return real_ping()

    monkeypatch.setattr(api.primary, "desktop_answers_ping", ping_then_restore)
    _desktop_reports(api, "shutting_down")

    assert not [c for c in api.calls if c[0] == "fsd"]


def test_observer_holds_desktop_ups_until_desktop_is_off(api, clock):
    """Desktop-only outage: only the observer cuts power, but the same race applies."""
    api.client.post("/api/ups/desktop-ups/event", headers=api.headers, json={"event": "ONBATT"})
    started = clock["now"]
    clock["off_at"] = started + DESKTOP_SHUTDOWN
    # What the observer reads from the primary that coordinates the desktop.
    api.primary.save_desktop_state({"status": "shutting_down"})

    api.observer._execute_phase_action(reason="phase_deadline")

    assert _first(api, "upscmd") - started >= DESKTOP_SHUTDOWN
