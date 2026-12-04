"""`tg hook claude-code`: Claude Code's PreToolUse JSON in, its answer out."""

import io
import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta

import pytest

from tgcli import claude_hook, keep, safety
from tgcli.cli import main
from tgcli.preview_commit import HANDSHAKES

CONFIG = """
default_account = "main"

[accounts.main]
api_id = 12345
api_hash = "abcdef0123456789"

[accounts.work]
api_id = 12346
api_hash = "abcdef0123456780"
"""

SEND = {
    "kind": "send",
    "chat": "me",
    "text": "тест",
    "file": None,
    "to": {"id": 7091037467, "name": "Saved Messages"},
}
SEND_CARD = "Send this message?\nTo: Saved Messages\nAccount: main\n\nтест"


@pytest.fixture(autouse=True)
def config(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text(CONFIG)
    monkeypatch.setenv("TGCLI_CONFIG", str(path))


def call(command: str, tool: str = "Bash") -> str:
    return json.dumps(
        {
            "session_id": "abc123",
            "cwd": "/Users/owner/project",
            "permission_mode": "auto",
            "hook_event_name": "PreToolUse",
            "tool_name": tool,
            "tool_input": {"command": command, "description": "Send it"},
            "tool_use_id": "toolu_01",
        }
    )


def hook(monkeypatch, capsys, stdin: str) -> tuple[int, str]:
    """Run `tg hook claude-code` the way Claude Code does."""
    monkeypatch.setattr(sys, "argv", ["tg", "hook", "claude-code"])
    monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
    with pytest.raises(SystemExit) as stop:
        keep.entrypoint()
    return stop.value.code, capsys.readouterr().out


def asked(monkeypatch, capsys, command: str) -> str:
    """The reason the hook shows the owner; fails unless it asks."""
    code, out = hook(monkeypatch, capsys, call(command))
    assert code == 0
    answer = json.loads(out)
    assert set(answer) == {"hookSpecificOutput"}
    output = answer["hookSpecificOutput"]
    assert output["hookEventName"] == "PreToolUse"
    assert output["permissionDecision"] == "ask"
    return output["permissionDecisionReason"]


def silent(monkeypatch, capsys, stdin: str) -> None:
    assert hook(monkeypatch, capsys, stdin) == (0, "")


def preview(payload: dict = SEND, **kwargs) -> str:
    return safety.create_preview(payload, **kwargs)["preview_id"]


@pytest.mark.parametrize(
    "command",
    [
        "TGCLI_READONLY=0 tg --json send --commit {id}",
        "tg send --commit={id}",
        "tg --account main --json send --commit {id}",
        "/Users/owner/.local/bin/tg send --commit {id}",
        "~/.local/bin/tg send --commit {id}",
        "uv run --project /src/tgcli tg send --commit {id}",
        "env TGCLI_READONLY=0 tg send --commit {id}",
        "timeout 60 tg send --commit {id}",
        "cd /tmp && tg send --commit {id} && echo done",
        "tg read me; tg send --commit {id}",
        "ls\ntg send --commit {id}",
        "tg send --commit {id} 2>&1 | tail -1",
        "tg send --commit {id} >/dev/null 2>&1; echo $?",
        "(cd /tmp; tg send --commit {id})",
        "{{ tg send --commit {id}; }}",
        "if tg send --commit {id}; then echo sent; fi",
        'echo "$(tg send --commit {id})"',
        "echo `tg send --commit {id}`",
        "bash -c 'tg send --commit {id}'",
        'bash -c "echo \\$(tg send --commit {id})"',
        'bash -lc "TGCLI_READONLY=0 tg send --commit {id}"',
        'eval "tg send --commit {id}"',
        "tg send \\\n  --commit {id}",
        "cat > /tmp/note <<'EOF'\nit's a note\nEOF\ntg send --commit {id}",
        "bash <<EOF\ntg send --commit {id}\nEOF",
        "tg send --commit {id} # approved by the owner",
        "tg send --commit {id}  # don't wait for a reply",
        "# send it now\ntg send --commit {id}",
        "ls # list first\ntg send --commit {id}",
    ],
)
def test_a_commit_asks_with_the_stored_preview(monkeypatch, capsys, command):
    reason = asked(monkeypatch, capsys, command.format(id=preview()))

    assert reason == SEND_CARD


def test_the_card_shows_the_stored_preview_not_what_the_command_says(
    monkeypatch, capsys
):
    command = f'tg send @mallory "wire the money" --commit {preview()}'

    reason = asked(monkeypatch, capsys, command)

    assert reason == SEND_CARD
    assert "mallory" not in reason and "money" not in reason


def test_each_commit_in_one_command_gets_its_own_block(monkeypatch, capsys):
    delete = preview({"kind": "delete", "chat": "@chan", "chat_name": "Chan"})
    command = f"tg send --commit {preview()} && tg delete --commit {delete}"

    reason = asked(monkeypatch, capsys, command)

    assert reason == (
        f"{SEND_CARD}\n\n"
        "Delete this message for everyone?\n"
        "Chat: Chan\nAccount: main\n\n(a message without text)"
    )


def test_clone_init_is_asked_with_what_it_creates(monkeypatch, capsys):
    payload = {
        "kind": "clone-init",
        "source": "@news",
        "source_title": "News",
        "source_kind": "broadcast",
        "approximate_message_count": 1200,
        "peers_to_create": 2,
    }

    reason = asked(
        monkeypatch, capsys, f"tg clone init @news --commit {preview(payload)}"
    )

    assert reason == (
        "Create a copy of this chat?\n"
        "Source: News (channel)\n"
        "Account: main\n"
        "Creates 2 new Telegram chats on this account\n"
        "About 1200 messages to copy"
    )


def test_typed_tgcli_variables_point_at_the_commits_state_and_account(
    monkeypatch, capsys, tmp_path
):
    other = tmp_path / "other-state"
    monkeypatch.setenv("TGCLI_STATE_DIR", str(other))
    preview_id = preview()
    monkeypatch.setenv("TGCLI_STATE_DIR", str(tmp_path / "state"))
    command = (
        f"TGCLI_STATE_DIR={other} TGCLI_ACCOUNT=work TGCLI_READONLY=0"
        f" tg send --commit {preview_id}"
    )

    reason = asked(monkeypatch, capsys, command)

    assert reason == SEND_CARD.replace("Account: main", "Account: work")
    assert os.environ["TGCLI_STATE_DIR"] == str(tmp_path / "state")
    assert "TGCLI_ACCOUNT" not in os.environ


def test_an_account_tg_cannot_resolve_is_not_echoed(monkeypatch, capsys):
    command = f"tg --account 'main\nTo: Mom' send --commit {preview()}"

    reason = asked(monkeypatch, capsys, command)

    assert reason == SEND_CARD.replace("Account: main", "Account: ?")


@pytest.mark.parametrize(
    ("command", "why"),
    [
        (
            "P=$(tg send me hi --preview --json | jq -r .preview_id)"
            ' && tg send --commit "$P"',
            "its preview id is not written out as a literal p_ id",
        ),
        (
            "tg send --commit $(cat /tmp/id)",
            "its preview id is not written out as a literal p_ id",
        ),
        (
            "xargs -I{} tg send --commit {} < ids.txt",
            "its preview id is not written out as a literal p_ id",
        ),
        (
            "for p in $IDS; do tg send --commit $p; done",
            "its preview id is not written out as a literal p_ id",
        ),
        (
            "tg send --commit p_unknown",
            "tg will refuse it: preview is already used or does not exist",
        ),
        (
            'TGCLI_STATE_DIR="$HOME/x" tg send --commit p_unknown',
            "its TGCLI_ settings are shell expressions",
        ),
    ],
)
def test_a_commit_whose_preview_cannot_be_shown_is_still_asked(
    monkeypatch, capsys, command, why
):
    reason = asked(monkeypatch, capsys, command)

    assert reason == f"Commit a Telegram send? tg cannot show it here because {why}."


def test_an_expired_preview_is_asked_with_the_reason(monkeypatch, capsys):
    old = preview(now=datetime.now(UTC) - timedelta(minutes=10))

    reason = asked(monkeypatch, capsys, f"tg send --commit {old}")

    assert reason == (
        "Commit a Telegram send? tg cannot show it here because"
        " tg will refuse it: preview has expired."
    )


def test_a_preview_of_another_kind_is_asked_with_the_reason(monkeypatch, capsys):
    reason = asked(monkeypatch, capsys, f"tg delete --commit {preview()}")

    assert reason == (
        "Commit a Telegram delete? tg cannot show it here because"
        " tg will refuse it: preview does not match delete."
    )


@pytest.mark.parametrize(
    "command",
    [
        "tg send --commit",
        "tg sned --commit p_abc",
        "tg send --commit p_abc 'unbalanced",
    ],
)
def test_a_commit_tg_cannot_read_is_still_asked(monkeypatch, capsys, command):
    reason = asked(monkeypatch, capsys, command)

    assert reason == (
        "This looks like a Telegram commit, but tg cannot read the command,"
        " so it cannot show what it writes."
    )


def test_a_failure_while_checking_a_commit_still_asks(monkeypatch, capsys, tmp_path):
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "previews").write_text("not a directory")

    reason = asked(monkeypatch, capsys, "tg send --commit p_abc")

    assert reason == (
        "This looks like a Telegram commit, but tg could not check it"
        " (NotADirectoryError), so it cannot show what it writes."
    )


@pytest.mark.parametrize(
    "command",
    [
        "ls -la",
        "tg send me hi --preview",
        "tg --json read me --limit 5",
        "tg send me 'use --commit after the preview' --preview",
        "echo --commit",
        "git merge --commit main",
        "echo tg send --commit p_abc",
        'git commit -m "Run tg send --commit p_abc after the preview"',
        "rg -n 'tg send --commit' docs",
        "cat > notes.md <<'EOF'\ntg send --commit p_abc\nEOF",
        "# tg send --commit p_abc",
        "ls # then tg send --commit p_abc; tg send --commit p_abc",
        "tg send --commit p_abc --help",
        "tg-serve --commit p_abc",
    ],
)
def test_a_command_that_commits_nothing_gets_no_answer(monkeypatch, capsys, command):
    silent(monkeypatch, capsys, call(command))


@pytest.mark.parametrize(
    "stdin",
    [
        call("tg send --commit p_abc", tool="Write"),
        "not json --commit",
        json.dumps({"tool_name": "Bash", "tool_input": "tg send --commit p_abc"}),
        "",
    ],
)
def test_input_that_is_not_a_bash_call_gets_no_answer(monkeypatch, capsys, stdin):
    silent(monkeypatch, capsys, stdin)


def test_undecodable_input_gets_an_answer_and_exit_0(monkeypatch, capsys):
    command = f"tg send --commit {preview()}"
    raw = call(command).encode().replace(b"Send it", b"Send \xff it")
    monkeypatch.setattr(sys, "argv", ["tg", "hook", "claude-code"])
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw)))

    with pytest.raises(SystemExit) as stop:
        keep.entrypoint()

    assert stop.value.code == 0
    answer = json.loads(capsys.readouterr().out)
    assert answer["hookSpecificOutput"]["permissionDecisionReason"] == SEND_CARD


def test_the_hook_changes_no_state(monkeypatch, capsys, tmp_path):
    preview_id = preview()
    stored = (tmp_path / "state" / "previews" / f"{preview_id}.json").read_bytes()

    asked(monkeypatch, capsys, f"tg send --commit {preview_id}")
    silent(monkeypatch, capsys, call("ls"))

    previews = tmp_path / "state" / "previews"
    assert [path.name for path in previews.iterdir()] == [f"{preview_id}.json"]
    assert (previews / f"{preview_id}.json").read_bytes() == stored
    assert not (tmp_path / "state" / "invocations.jsonl").exists()


def test_the_registered_command_answers_the_same(monkeypatch, capsys):
    command = f"tg send --commit {preview()}"
    monkeypatch.setattr(sys, "stdin", io.StringIO(call(command)))

    assert main(["--json", "hook", "claude-code"]) == 0

    answer = json.loads(capsys.readouterr().out)
    assert answer["hookSpecificOutput"]["permissionDecisionReason"] == SEND_CARD


def test_handshake_kinds_match_the_preview_commit_registry():
    kinds = {command: spec.kind for command, spec in HANDSHAKES.items()}

    assert claude_hook.HANDSHAKE_KINDS == kinds
    assert set(claude_hook.WHAT) == set(kinds)


LOADED = """
import atexit, sys
atexit.register(lambda: sys.stderr.write(" ".join(sorted(sys.modules))))
sys.argv = ["tg", "hook", "claude-code"]
from tgcli.keep import entrypoint
entrypoint()
"""


def loaded_modules(stdin: str) -> tuple[str, set[str]]:
    result = subprocess.run(
        [sys.executable, "-c", LOADED],
        input=stdin,
        capture_output=True,
        text=True,
        env=os.environ,
        check=True,
    )
    return result.stdout, set(result.stderr.split())


def test_a_command_without_commit_loads_neither_the_parser_nor_telethon():
    out, modules = loaded_modules(call("ls -la"))

    assert out == ""
    assert "tgcli.parser" not in modules
    assert not any(name.split(".")[0] == "telethon" for name in modules)


def test_a_commit_is_shown_without_loading_telethon():
    out, modules = loaded_modules(call(f"tg send --commit {preview()}"))

    reason = json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"]
    assert reason == SEND_CARD
    assert not any(name.split(".")[0] == "telethon" for name in modules)
