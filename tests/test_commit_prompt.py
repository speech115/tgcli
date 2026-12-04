"""What the owner reads before each kind of commit, rendered from its preview."""

from tgcli.commit_prompt import MAX_CHARS, MAX_PATH, Prompt, render


def test_send_to_saved_messages_is_one_russian_line_without_the_default_account():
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

    prompt = render(payload, "main", "main")

    assert prompt == Prompt(
        title="Отправить в Telegram?",
        message="Кому: Избранное · ответ на сообщение 12 · без звука · «тест»",
    )
    assert "\n" not in prompt.line()


def test_an_account_other_than_the_default_is_named():
    payload = {"kind": "send", "chat": "@bob", "text": "hi", "to": {"name": "Bob"}}

    assert render(payload, "work", "main").message == "Кому: Bob · «hi» · аккаунт work"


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

    assert render(payload, "main", "main") == Prompt(
        title="Отправить файл в Telegram?",
        message="Кому: Alice · файл ~/Desktop/report.pdf (2.3 МБ)",
    )


def test_a_long_file_path_keeps_its_end():
    path = "/srv/" + "deep/" * 40 + "report.pdf"
    payload = {"kind": "send", "chat": "@alice", "text": "", "file": path}

    [file_part] = [
        part
        for part in render(payload, "main", "main").message.split(" · ")
        if part.startswith("файл ")
    ]

    assert file_part.startswith("файл …")
    assert file_part.endswith("/deep/report.pdf")
    assert len(file_part) == len("файл ") + MAX_PATH


def test_edit_shows_the_text_before_and_after():
    payload = {
        "kind": "edit",
        "chat": "@chan",
        "chat_name": "Chan",
        "message_id": 2,
        "old_text": "Meet at 5",
        "text": "Meet at 6",
    }

    assert render(payload, "main", "main") == Prompt(
        title="Изменить сообщение в Telegram?",
        message="Чат: Chan · было «Meet at 5» → станет «Meet at 6»",
    )


def test_delete_shows_the_message_that_goes_away():
    with_text = {
        "kind": "delete",
        "chat": "me",
        "chat_name": "Saved Messages",
        "text": "тест",
    }
    without = {"kind": "delete", "chat": "@chan", "chat_name": "Chan", "text": ""}

    assert render(with_text, "main", "main") == Prompt(
        title="Удалить сообщение у всех в Telegram?",
        message="Чат: Избранное · «тест»",
    )
    assert render(without, "main", "main").message == "Чат: Chan · сообщение без текста"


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

    assert render(payload, "main", "main") == Prompt(
        title="Переслать сообщение в Telegram?",
        message=(
            "Откуда: Chan · куда: Alice · без подписи «Переслано от»"
            " · вложение: document · «Q3 report»"
        ),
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

    assert render(payload, "main", "main") == Prompt(
        title="Создать копию чата в Telegram?",
        message=(
            "Источник: News (канал) · новых чатов в Telegram: 2"
            " · примерно 1200 сообщений"
        ),
    )


def test_an_unknown_kind_still_names_its_action_chat_and_text():
    payload = {"kind": "pin", "chat": "@chan", "text": "pinned words"}

    assert render(payload, "main", "main") == Prompt(
        title="Разрешить запись в Telegram?",
        message="Действие: pin · чат: @chan · «pinned words»",
    )


def test_an_older_preview_without_names_falls_back_to_the_chat_reference():
    edit = render(
        {"kind": "edit", "chat": "@x", "old_text": "a", "text": "b"}, "m", "m"
    )
    send = render({"kind": "send", "chat": "@bob", "text": "hi"}, "m", "m")

    assert edit.message.startswith("Чат: @x · ")
    assert send.message.startswith("Кому: @bob · ")


def test_hidden_characters_show_and_long_text_is_cut_on_one_line():
    payload = {
        "kind": "send",
        "chat": "@eve",
        "text": "pay‮evil​\nline two\n" + "x" * (2 * MAX_CHARS),
        "to": {"id": 1, "name": "Eve‮\nAdmin"},
    }

    message = render(payload, "main", "main").message

    assert message.startswith(
        "Кому: Eve\\u202e Admin · «pay\\u202eevil\\u200b ↵ line two ↵ x"
    )
    assert message.endswith(" символов)")
    assert "\n" not in message
    assert "‮" not in message and "​" not in message
