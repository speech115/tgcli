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
