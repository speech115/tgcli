import json

import pytest

from tgcli import output


def test_emit_json_escapes_del_and_c1_but_keeps_the_data(capsys):
    hostile = "a\x7fb\x9b2Kc\x9d8;;x\x9cd"
    output.emit_json({"s": hostile, "ru": "привет"})
    out = capsys.readouterr().out
    assert not any(0x7F <= ord(ch) <= 0x9F for ch in out)
    assert "\\u009b" in out and "привет" in out
    assert json.loads(out) == {"s": hostile, "ru": "привет"}


def test_emit_json_writes_nothing_when_encoding_fails_late(capsys):
    data = {"first": "written?"}
    data["loop"] = data
    with pytest.raises(ValueError):
        output.emit_json(data)
    assert capsys.readouterr().out == ""


def test_emit_readable_is_the_json_document_indented_and_escaped(capsys):
    hostile = "a\x7fb\x9bc"
    output.emit_readable({"s": hostile, "ru": "привет"})
    out = capsys.readouterr().out
    assert out.startswith('{\n  "s"')
    assert "\x7f" not in out and "\x9b" not in out
    assert json.loads(out) == {"s": hostile, "ru": "привет"}


def test_note_masks_phones_and_strips_controls_while_keeping_newlines(capsys):
    output.note("warning for +79991234567: \x1b[31mboom\r\nline2")
    err = capsys.readouterr().err
    assert "+79991234567" not in err
    assert "\x1b" not in err
    assert "\r" not in err
    assert "boom\nline2\n" in err
