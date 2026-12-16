import logging
import shutil
import subprocess
from config import UI_PROMPT_TIMEOUT

logger = logging.getLogger(__name__)


# What the desktop does when the outage prompt gets no answer.
DEFAULT_CHOICE = "sleep"

DIALOG_DISMISSED = 1  # Cancel, Esc or window closed (zenity and kdialog)
ZENITY_TIMED_OUT = 5


def run_dialog(cmd: list[str], timeout: int | None = None) -> tuple[int, str]:
    """Exit code and stdout of a dialog. stderr stays out of the answer (it goes to
    the journal): Qt and GTK print warnings there. A dialog still open after `timeout`
    seconds is closed and raises subprocess.TimeoutExpired."""
    proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        text=True,
        check=False,
        timeout=timeout,
    )
    return proc.returncode, proc.stdout.strip()


def notify(title: str, text: str) -> None:
    if shutil.which("notify-send"):
        subprocess.run(["notify-send", title, text], check=False)


def prompt_soft_suspend() -> str:
    """Ask what to do about the outage: 'sleep', 'shutdown' or 'cancel'.

    'shutdown' is returned only if the user confirmed it. No answer, a failing dialog
    or no dialog tool at all gives DEFAULT_CHOICE. Exit code 1 always means 'cancel':
    a dialog that fails with it (zenity without a display) looks like a dismissed one.
    """
    title = "UPS Power Warning"
    text = "Power outage detected! What should the computer do?"

    timeout = UI_PROMPT_TIMEOUT

    logger.info(f"Prompting user for action (timeout={timeout}s)")

    if shutil.which("zenity"):
        tool = "zenity"
        cmd = [
            "zenity",
            "--list",
            "--radiolist",
            "--title",
            title,
            "--text",
            text,
            "--column",
            "",
            "--column",
            "Option",
            "TRUE",
            "Sleep",
            "FALSE",
            "Shutdown",
            "--timeout",
            str(timeout),
        ]
        close_after = None  # zenity closes itself
    elif shutil.which("kdialog"):
        tool = "kdialog"
        cmd = [
            "kdialog",
            "--menu",
            text,
            "sleep",
            "Sleep",
            "shutdown",
            "Shutdown",
            "cancel",
            "Cancel",
            "--default",
            "Sleep",  # matched against the label, not the tag
        ]
        # kdialog has no timeout option; 0 means no limit, as for zenity
        close_after = timeout if timeout > 0 else None
    else:
        logger.error(
            f"No UI tool (zenity/kdialog) found. Notifying and defaulting to '{DEFAULT_CHOICE}'."
        )
        notify(title, text)
        return DEFAULT_CHOICE

    logger.info(f"Using {tool} for prompt")
    try:
        code, out = run_dialog(cmd, close_after)
    except subprocess.TimeoutExpired:
        logger.warning(f"{tool} timed out after {timeout}s. Defaulting to '{DEFAULT_CHOICE}'.")
        return DEFAULT_CHOICE
    except OSError as e:
        logger.error(f"{tool} could not be started: {e}. Defaulting to '{DEFAULT_CHOICE}'.")
        return DEFAULT_CHOICE

    if code == DIALOG_DISMISSED:
        logger.info(f"User dismissed the {tool} dialog (Cancel/close). Returning 'cancel'.")
        return "cancel"

    # zenity prints the selected row on timeout as well; that is not an answer.
    if code == ZENITY_TIMED_OUT:
        logger.warning(f"{tool} timed out after {timeout}s. Defaulting to '{DEFAULT_CHOICE}'.")
        return DEFAULT_CHOICE

    choice = out.lower()  # zenity prints the label, kdialog the tag
    if code == 0 and choice in {"sleep", "shutdown", "cancel"}:
        logger.info(f"User selected via {tool}: {choice}")
        return choice

    logger.error(
        f"{tool} gave no usable answer (code {code}, output {out!r}). Defaulting to '{DEFAULT_CHOICE}'."
    )
    return DEFAULT_CHOICE


def show_critical_warning() -> None:
    title = "UPS Critical Shutdown"
    text = "Battery level is critical. The computer will shut down now."

    if shutil.which("zenity"):
        subprocess.run(
            [
                "zenity",
                "--warning",
                "--title",
                title,
                "--text",
                text,
                "--timeout",
                str(UI_PROMPT_TIMEOUT),
            ],
            check=False,
        )
        return

    if shutil.which("kdialog"):
        subprocess.run(
            [
                "kdialog",
                "--sorry",
                text,
                "--title",
                title,
                "--timeout",
                str(UI_PROMPT_TIMEOUT),
            ],
            check=False,
        )
        return

    notify(title, text)
