"""Tests for the native dialog / URL open escape hatch."""

from __future__ import annotations

import shutil
import subprocess
from types import SimpleNamespace

import pytest

from tgcli import desktop
from tgcli.errors import PolicyError

REAL_DIALOG_AVAILABLE = desktop.dialog_available


@pytest.fixture(autouse=True)
def real_dialog_check(monkeypatch):
    monkeypatch.setattr(desktop, "dialog_available", REAL_DIALOG_AVAILABLE)


@pytest.mark.skipif(shutil.which("osascript") is None, reason="needs osascript")
def test_any_text_reaches_applescript_unchanged_and_cannot_end_its_string():
    text = (
        'say "hi" & do shell script "touch /tmp/x" & "\\" \\\\'
        "\nnext line\r\nwindows\rold mac\ttab\x00nul\x1b ✓ мир ‮"
    )
    script = f"return {desktop._literal(text)}"

    result = subprocess.run(
        ["osascript", "-"],
        input=script,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )

    expected = (
        text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    ).replace("\x1b", "")
    assert result.stdout.removesuffix("\n") == expected


def test_ask_secret_hidden_false_omits_hidden_clause(monkeypatch):
    monkeypatch.setattr(desktop.sys, "platform", "darwin")
    monkeypatch.setattr(desktop.shutil, "which", lambda name: f"/bin/{name}")

    def fake_run(argv, **kwargs):
        assert "with hidden answer" not in argv[2]
        return SimpleNamespace(returncode=0, stdout="text returned:12345\n")

    monkeypatch.setattr(desktop.subprocess, "run", fake_run)
    assert desktop.ask_secret("T", "code", hidden=False) == "12345"


def test_ask_secret_falls_back_when_osascript_missing(monkeypatch):
    monkeypatch.setattr(desktop.sys, "platform", "darwin")
    monkeypatch.setattr(desktop.shutil, "which", lambda name: None)
    monkeypatch.setattr(desktop.sys.stdin, "readline", lambda: "no-dialog\n")
    assert desktop.ask_secret("T", "P", hidden=True) == "no-dialog"


def test_ask_secret_cancel_raises_clean_error(monkeypatch):
    monkeypatch.setattr(desktop.sys, "platform", "darwin")
    monkeypatch.setattr(desktop.shutil, "which", lambda name: f"/bin/{name}")

    def fake_run(argv, **kwargs):
        return SimpleNamespace(returncode=1, stdout="", stderr="User canceled.")

    monkeypatch.setattr(desktop.subprocess, "run", fake_run)
    with pytest.raises(PolicyError, match="cancelled"):
        desktop.ask_secret("T", "P", hidden=True)
