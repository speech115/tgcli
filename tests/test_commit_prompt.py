"""What the owner reads before each kind of commit, rendered from its preview."""

from tgcli.commit_prompt import MAX_CHARS, MAX_LINES, MAX_PATH, Prompt, render


def test_send_names_the_chat_account_options_and_text():
    payload = {
        "kind": "send",
        "chat": "me",
        "text": "тест",
        "file": None,
        "reply_to": 12,
        "topic": None,
        "silent": True,
        "to": {"id": 7091037467, "name": "Saved Messages"},
    }

    assert render(payload, "main") == Prompt(
        title="Send this message?",
        message=(
            "To: Saved Messages\n"
            "Account: main\n"
            "In reply to message 12\n"
            "Without a notification\n"
            "\n"
            "тест"
        ),
        button="Send",
    )


def test_send_of_a_file_names_the_file_and_its_size(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    payload = {
        "kind": "send",
        "chat": "@alice",
        "text": "",
        "file": str(tmp_path / "Desktop" / "report.pdf"),
        "file_size": 2_400_000,
        "to": {"id": 7, "name": "Alice"},
    }

    assert render(payload, "main") == Prompt(
        title="Send this file?",
        message="To: Alice\nAccount: main\nFile: ~/Desktop/report.pdf (2.3 MB)",
        button="Send",
    )


def test_a_long_file_path_keeps_its_end():
    path = "/srv/" + "deep/" * 40 + "report.pdf"
    payload = {"kind": "send", "chat": "@alice", "text": "", "file": path}

    [file_line] = [
        line
        for line in render(payload, "main").message.splitlines()
        if line.startswith("File: ")
    ]

    assert file_line.startswith("File: …")
    assert file_line.endswith("/deep/report.pdf")
    assert len(file_line) == len("File: ") + MAX_PATH


def test_edit_shows_the_text_before_and_after():
    payload = {
        "kind": "edit",
        "chat": "@chan",
        "chat_name": "Chan",
        "message_id": 2,
        "old_text": "Meet at 5",
        "text": "Meet at 6",
    }

    assert render(payload, "work") == Prompt(
        title="Edit your message?",
        message=(
            "Chat: Chan\nAccount: work\n\nBefore:\nMeet at 5\n\nAfter:\nMeet at 6"
        ),
        button="Edit",
    )


def test_delete_shows_the_message_that_goes_away():
    payload = {"kind": "delete", "chat": "@chan", "chat_name": "Chan", "text": ""}

    assert render(payload, "main") == Prompt(
        title="Delete this message for everyone?",
        message="Chat: Chan\nAccount: main\n\n(a message without text)",
        button="Delete",
    )


def test_forward_shows_where_from_where_to_and_how():
    payload = {
        "kind": "forward",
        "from_chat": "@chan",
        "chat": "@alice",
        "copy": True,
        "silent": False,
        "from": {"id": 5, "name": "Chan"},
        "to": {"id": 7, "name": "Alice"},
        "text": "Q3 report",
        "media_kind": "document",
    }

    assert render(payload, "main") == Prompt(
        title="Forward this message?",
        message=(
            "From: Chan\n"
            "To: Alice\n"
            "Account: main\n"
            'Without the "Forwarded from" header\n'
            "Attachment: document\n"
            "\n"
            "Q3 report"
        ),
        button="Forward",
    )


def test_clone_init_says_what_it_creates():
    payload = {
        "kind": "clone-init",
        "source": "@news",
        "source_title": "News",
        "source_kind": "broadcast",
        "replace": False,
        "no_comments": False,
        "approximate_message_count": 1200,
        "peers_to_create": 2,
    }

    assert render(payload, "main") == Prompt(
        title="Create a copy of this chat?",
        message=(
            "Source: News (channel)\n"
            "Account: main\n"
            "Creates 2 new Telegram chats on this account\n"
            "About 1200 messages to copy"
        ),
        button="Create",
    )


def test_an_unknown_kind_still_names_its_action_chat_and_text():
    payload = {"kind": "pin", "chat": "@chan", "text": "pinned words"}

    assert render(payload, "main") == Prompt(
        title="Allow this Telegram write?",
        message="Action: pin\nChat: @chan\nAccount: main\n\npinned words",
        button="Allow",
    )


def test_an_older_preview_without_names_falls_back_to_the_chat_reference():
    edit = render({"kind": "edit", "chat": "me", "old_text": "a", "text": "b"}, "x")
    send = render({"kind": "send", "chat": "@bob", "text": "hi"}, "x")

    assert edit.message.startswith("Chat: me\n")
    assert send.message.startswith("To: @bob\n")


def test_hidden_characters_show_and_long_text_is_cut_where_it_says_so():
    lines = "\n".join(f"line {n}" for n in range(MAX_LINES + 5))
    payload = {
        "kind": "send",
        "chat": "@eve",
        "text": "pay‮evil​" + "\n" + lines + "x" * (2 * MAX_CHARS),
        "to": {"id": 1, "name": "Eve‮\nAdmin"},
    }

    message = render(payload, "main").message

    assert message.startswith("To: Eve\\u202e Admin\nAccount: main\n\n")
    assert "pay\\u202eevil\\u200b" in message
    assert f"line {MAX_LINES - 2}" in message
    assert f"line {MAX_LINES - 1}" not in message
    assert message.endswith("more characters not shown)")
    assert "‮" not in message and "​" not in message
