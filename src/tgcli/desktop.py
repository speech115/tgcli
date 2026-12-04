"""Platform escape hatch for native dialogs, notifications and the browser.

Nothing else in the project may call `osascript` or open a browser.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import webbrowser
from typing import Literal

from tgcli.errors import PolicyError

CONFIRM_TIMEOUT_S = 110

Answer = Literal["confirmed", "declined", "unanswered", "failed"]

_CONTROL = re.compile("[\x00-\x1f\x7f]")


def dialog_available() -> bool:
    return sys.platform == "darwin" and shutil.which("osascript") is not None


def open_url(url: str) -> bool:
    """Open `url` in the person's default browser; False when none opened."""
    try:
        return webbrowser.open(url)
    except webbrowser.Error:
        return False


def ask_secret(title: str, prompt: str, *, hidden: bool) -> str:
    """Collect a secret without putting it on argv.

    Tries a native `osascript` dialog on macOS when available; otherwise reads
    one line from stdin. The secret never appears in any subprocess argument.
    """
    if dialog_available():
        return _ask_osascript(title, prompt, hidden=hidden)
    return sys.stdin.readline().rstrip("\n")


def confirm(
    title: str, message: str, button: str, *, timeout: int = CONFIRM_TIMEOUT_S
) -> Answer:
    """Ask the person to approve one action in a native alert.

    Only a click on `button` approves. Cancel is the default button and the
    Escape key, so Return declines; no answer within `timeout` seconds, or an
    alert that cannot be shown, declines too. The text reaches `osascript` on
    stdin, never on argv.
    """
    script = "\n".join(
        (
            f"set answer to display alert {_literal(title)}"
            f" message {_literal(message)}"
            f' buttons {{"Cancel", {_literal(button)}}}'
            ' default button "Cancel" cancel button "Cancel"'
            f" giving up after {timeout}",
            'if gave up of answer then return "unanswered"',
            f"if button returned of answer is {_literal(button)}"
            ' then return "confirmed"',
            'return "declined"',
        )
    )
    try:
        result = subprocess.run(
            ["osascript", "-"],
            input=script,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=timeout + 15,
        )
    except subprocess.TimeoutExpired:
        return "unanswered"
    except (OSError, ValueError, subprocess.SubprocessError):
        return "failed"
    if result.returncode != 0:
        return "declined" if "(-128)" in result.stderr else "failed"
    answer = result.stdout.strip()
    if answer in ("confirmed", "declined", "unanswered"):
        return answer
    return "failed"


def _literal(text: str) -> str:
    """`text` as an AppleScript string literal; no text can end it early."""
    escaped = (
        text.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\r\n", "\n")
        .replace("\r", "\n")
        .replace("\n", "\\n")
        .replace("\t", "\\t")
    )
    return f'"{_CONTROL.sub("", escaped)}"'


def _ask_osascript(title: str, prompt: str, *, hidden: bool) -> str:
    hidden_clause = " with hidden answer" if hidden else ""
    script = (
        f"display dialog {_literal(prompt)} with title {_literal(title)} "
        f'default answer ""{hidden_clause}'
    )
    result = subprocess.run(
        ["osascript", "-e", script],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise PolicyError("secret dialog cancelled or unavailable")
    text = result.stdout
    marker = "text returned:"
    if marker in text:
        value = text.split(marker, 1)[1]
        return value.rstrip("\r\n")
    return text.rstrip("\r\n")
