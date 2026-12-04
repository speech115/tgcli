import json

import pytest

from tgcli import preview_commit, safety
from tgcli.cli import main


def test_preview_commit_registry_covers_every_handshake():
    assert {
        selector: spec.kind for selector, spec in preview_commit.HANDSHAKES.items()
    } == {
        "send": "send",
        "edit": "edit",
        "delete": "delete",
        "forward": "forward",
        "clone init": "clone-init",
    }


def test_legacy_consume_preview_is_not_a_production_seam():
    assert not hasattr(safety, "consume_preview")


@pytest.mark.parametrize(
    "argv",
    [
        ["send", "--commit", "p_x", "--format", "html"],
        ["send", "--commit", "p_x", "--format", "md"],
        ["edit", "--commit", "p_x", "--format", "html"],
        ["forward", "--commit", "p_x", "--copy"],
        ["forward", "--commit", "p_x", "--silent"],
        ["forward", "--commit", "p_x", "@chan", "42", "@alice"],
        ["clone", "init", "@source", "--commit", "p_x", "--replace"],
        ["clone", "init", "@source", "--commit", "p_x", "--no-comments"],
    ],
)
def test_commit_refuses_every_preview_flag(argv, monkeypatch, capsys):
    monkeypatch.setenv("TGCLI_NO_SEND", "1")
    monkeypatch.setenv("TGCLI_READONLY", "1")

    assert main(["--json", *argv]) == 1

    out = capsys.readouterr()
    assert json.loads(out.out)["error"]["code"] == "USAGE"
    command = " ".join(argv[:2]) if argv[0] == "clone" else argv[0]
    assert f"{command} --commit accepts only a preview id" in out.err


@pytest.mark.parametrize(
    ("command", "kind", "payload"),
    [
        (
            "send",
            "send",
            {"kind": "send", "chat": "@alice", "text": "hi", "random_id": 1},
        ),
        (
            "edit",
            "edit",
            {"kind": "edit", "chat": "@alice", "message_id": 7, "text": "new"},
        ),
        ("delete", "delete", {"kind": "delete", "chat": "@alice", "message_id": 7}),
        (
            "forward",
            "forward",
            {
                "kind": "forward",
                "from_chat": "@chan",
                "message_id": 7,
                "to_chat": "@alice",
                "random_id": 2,
            },
        ),
    ],
)
def test_every_audited_handshake_writes_audit_before_telegram_mutation(
    command, kind, payload, tmp_path, monkeypatch, capsys
):
    from tests.conftest import FakeClient, make_session_fake

    cfg = tmp_path / "config.toml"
    cfg.write_text(
        'default_account = "main"\n[accounts.main]\napi_id = 1\napi_hash = "h"\n'
    )
    monkeypatch.setenv("TGCLI_CONFIG", str(cfg))
    monkeypatch.setenv("TGCLI_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("TGCLI_READONLY", raising=False)
    monkeypatch.delenv("TGCLI_NO_SEND", raising=False)

    calls: list[str] = []

    async def fail_commit(tg, args, account):
        calls.append(command)
        raise RuntimeError("boom after before-audit")

    spec = preview_commit.HANDSHAKES[command]
    monkeypatch.setitem(
        preview_commit.HANDSHAKES,
        command,
        preview_commit.Handshake(**{**vars(spec), "commit_call": fail_commit}),
    )
    make_session_fake(monkeypatch, FakeClient())

    preview = safety.create_preview(payload)
    monkeypatch.setattr(safety, "audit_path", lambda: tmp_path)
    assert main(["--json", command, "--commit", preview["preview_id"]]) == 2
    assert calls == [], "unwritable audit must block before Telegram RPC"
    capsys.readouterr()

    real_audit = tmp_path / "state" / "audit.jsonl"
    monkeypatch.setattr(safety, "audit_path", lambda: real_audit)
    assert main(["--json", command, "--commit", preview["preview_id"]]) == 1
    assert calls == [command]
    entries = [json.loads(line) for line in real_audit.read_text().splitlines()]
    assert [entry["action"] for entry in entries] == [kind]
    assert entries[0]["preview_id"] == preview["preview_id"]
