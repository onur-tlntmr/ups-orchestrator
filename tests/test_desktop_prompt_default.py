"""The outage prompt on the desktop must sleep, not power off, when nobody answers.

Shutdown used to be preselected and was also the result of every timeout and dialog
failure, so an unattended desktop was powered off. Powering off from the prompt now
takes a confirmed Shutdown.

ONBATT is posted to the agent's real handler. The dialogs are fake scripts in the only
PATH entry; the agent's own commands (suspend, poweroff) are recorded, never run.
"""
import os
import threading
from http.server import ThreadingHTTPServer
from types import SimpleNamespace

import pytest
import requests

from conftest import InlineThread

SUSPEND = [["systemctl", "suspend"]]
# The desktop has no NUT, so fsd fails and systemctl does the work.
POWER_OFF = [
    ["pidof", "upsmon"],
    ["sudo", "-n", "upsmon", "-c", "fsd"],
    ["systemctl", "poweroff"],
]


@pytest.fixture
def prompt_timeout(monkeypatch, request):
    """Read by the agent's config at import, so it must come before `agent`."""
    monkeypatch.setenv("UPS_UI_PROMPT_TIMEOUT", getattr(request, "param", "1"))


@pytest.fixture
def desktop(prompt_timeout, agent, monkeypatch, tmp_path):
    """The agent with fake dialogs, a fake server and recorded commands."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", str(bin_dir))

    h = SimpleNamespace(commands=[], acks=[], failing=[["sudo", "-n", "upsmon", "-c", "fsd"]],
                        server_reply={"allow": True})

    def run_cmd(cmd):
        h.commands.append(cmd)
        return (1, "failed") if cmd in h.failing else (0, "")

    def server_post(url, json, **kw):
        if h.server_reply is None:
            raise ConnectionError("server unreachable")
        if url.endswith("/ack"):
            h.acks.append((json["status"], json["result"]))
        return SimpleNamespace(status_code=200, text="", json=lambda: h.server_reply)

    monkeypatch.setattr(agent, "run_cmd", run_cmd)
    monkeypatch.setattr(agent, "requests", SimpleNamespace(post=server_post))
    # Inline worker: when the POST returns, the command has been handled.
    monkeypatch.setattr(agent, "threading", SimpleNamespace(Thread=InlineThread))
    monkeypatch.setattr(agent, "SUSPEND_RETRY_DELAY", 0)

    def install(tool, body):
        script = bin_dir / tool
        script.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > {tmp_path}/{tool}.args\n{body}\n')
        script.chmod(0o755)

    def args(tool):
        return (tmp_path / f"{tool}.args").read_text().splitlines()

    server = ThreadingHTTPServer(("127.0.0.1", 0), agent.LocalHandler)
    # server_close() then waits for the handlers. One that outlived the test would find
    # the real run_cmd back in place and could power off this machine.
    server.daemon_threads = False
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def push(command, **payload):
        resp = requests.post(f"http://127.0.0.1:{server.server_port}/command",
                             headers={"X-UPS-Token": agent.SHARED_TOKEN},
                             json={"id": "cmd-1", "command": command, "payload": payload},
                             timeout=20)
        assert resp.status_code == 202

    h.zenity = lambda body: install("zenity", body)
    # Like the real one, refuses options it does not know.
    h.kdialog = lambda body: install("kdialog", (
        'for a in "$@"; do\n'
        '  [ "$a" = --timeout ] && { echo "Unknown option \'timeout\'." >&2; exit 1; }\n'
        f'done\n{body}'))
    h.args = args
    h.outage = lambda: push("ups_state", event="ONBATT")
    h.push = push
    yield h
    server.shutdown()
    server.server_close()


# --- no answer: sleep ---------------------------------------------------------

@pytest.mark.parametrize("printed", ["", "Sleep", "Shutdown"])
def test_zenity_timeout_suspends(desktop, printed):
    """zenity prints the selected row on timeout too; selected is not confirmed."""
    desktop.zenity(f'echo "{printed}"; exit 5')
    desktop.outage()
    assert desktop.commands == SUSPEND
    assert desktop.acks == [("done", {"action": "suspended"})]


def test_zenity_preselects_sleep(desktop):
    desktop.zenity("exit 5")
    desktop.outage()
    args = desktop.args("zenity")
    rows = args.index("TRUE")
    assert args[rows:rows + 4] == ["TRUE", "Sleep", "FALSE", "Shutdown"]
    assert args[args.index("--timeout") + 1] == "1"


def test_kdialog_timeout_suspends_and_closes_the_dialog(desktop, tmp_path):
    # Outlives the 20 s request timeout: only the agent can close it in time.
    desktop.kdialog(f"echo $$ > {tmp_path}/pid; exec /bin/sleep 30")
    desktop.outage()
    assert desktop.commands == SUSPEND
    with pytest.raises(ProcessLookupError):
        os.kill(int((tmp_path / "pid").read_text()), 0)


@pytest.mark.parametrize("prompt_timeout", ["0"], indirect=True)
def test_kdialog_without_a_time_limit_waits_for_the_answer(desktop):
    """0 means no limit, as it does for zenity's own --timeout."""
    desktop.kdialog("/bin/sleep 0.5; echo cancel")
    desktop.outage()
    assert desktop.commands == []


def test_kdialog_gets_only_supported_options_and_preselects_sleep(desktop):
    desktop.kdialog("echo sleep")
    desktop.outage()
    args = desktop.args("kdialog")
    assert [a for a in args if a.startswith("--")] == ["--menu", "--default"]
    menu = args.index("--menu") + 2
    assert args[menu:menu + 6] == ["sleep", "Sleep", "shutdown", "Shutdown", "cancel", "Cancel"]
    assert args[args.index("--default") + 1] == "Sleep"  # kdialog matches the label


@pytest.mark.parametrize("tool", ["zenity", "kdialog"])
@pytest.mark.parametrize("result", ["exit 255", "echo Shutdown; exit 255", "exit 0", "echo junk"])
def test_dialog_failure_suspends(desktop, tool, result):
    getattr(desktop, tool)(result)
    desktop.outage()
    assert desktop.commands == SUSPEND


def test_dialog_that_cannot_be_started_suspends(desktop, tmp_path):
    desktop.zenity("exit 0")
    (tmp_path / "bin" / "zenity").write_text("#!/nonexistent/interpreter\n")
    desktop.outage()
    assert desktop.commands == SUSPEND


def test_no_dialog_tool_notifies_and_suspends(desktop, tmp_path):
    notify_send = tmp_path / "bin" / "notify-send"
    notify_send.write_text(f'#!/bin/sh\necho "$1" > {tmp_path}/notified\n')
    notify_send.chmod(0o755)
    desktop.outage()
    assert desktop.commands == SUSPEND
    assert (tmp_path / "notified").read_text() == "UPS Power Warning\n"


# --- the user answers ---------------------------------------------------------

@pytest.mark.parametrize("tool, printed", [("zenity", "Shutdown"), ("kdialog", "shutdown")])
def test_confirmed_shutdown_powers_off(desktop, tool, printed):
    """Toolkit warnings on stderr must not hide the answer."""
    getattr(desktop, tool)(f'echo "Qt: some warning" >&2; echo {printed}')
    desktop.outage()
    assert desktop.commands == POWER_OFF
    assert desktop.acks == [("done", {"action": "shutdown"})]


@pytest.mark.parametrize("tool, printed", [("zenity", "Sleep"), ("kdialog", "sleep")])
def test_confirmed_sleep_suspends(desktop, tool, printed):
    getattr(desktop, tool)(f"echo {printed}")
    desktop.outage()
    assert desktop.commands == SUSPEND


@pytest.mark.parametrize("tool, result", [
    ("zenity", "exit 1"), ("kdialog", "exit 1"), ("kdialog", "echo cancel"),
])
def test_dismissed_dialog_is_cancelled(desktop, tool, result):
    getattr(desktop, tool)(result)
    desktop.outage()
    assert desktop.commands == []
    assert desktop.acks == [("cancelled", {"reason": "user_cancelled"})]


# --- what the default must not change -----------------------------------------

@pytest.mark.parametrize("result", ["exit 5", "echo Shutdown"])
def test_nothing_runs_when_the_server_rejects_the_command(desktop, result):
    """Power came back while the dialog was open."""
    desktop.zenity(result)
    desktop.server_reply = {"allow": False}
    desktop.outage()
    assert desktop.commands == []


def test_critical_shutdown_powers_off_without_asking(desktop):
    desktop.zenity("exit 1")  # dismissing the warning does not stop it
    desktop.push("critical_shutdown")
    assert desktop.commands == POWER_OFF
    assert "--list" not in desktop.args("zenity")


def test_unanswered_prompt_powers_off_when_the_server_is_unreachable(desktop):
    desktop.zenity("exit 5")
    desktop.server_reply = None
    desktop.outage()
    assert desktop.commands == POWER_OFF


def test_unanswered_prompt_powers_off_when_suspend_keeps_failing(desktop):
    desktop.zenity("exit 5")
    desktop.failing += SUSPEND
    desktop.outage()
    assert desktop.commands == SUSPEND * 3 + POWER_OFF
