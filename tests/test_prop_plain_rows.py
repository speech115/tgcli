"""Properties of `--plain` output: no cell can forge a column or a row.

The fixed bugs were a sender name, a message text and a resolved peer name
that carried their own tab or newline into a TSV row. One file, so the whole
area goes together if `--plain` is ever removed.
"""

from __future__ import annotations

import datetime as dt

from hypothesis import HealthCheck, given, settings, strategies as st

from tests.conftest import FakeClient, make_session_fake, ns
from tgcli import output
from tgcli.cli import main

FIXTURES_OK = [HealthCheck.function_scoped_fixture]
CONTROLS = {*range(0x00, 0x20), 0x7F, *range(0x80, 0xA0)}
HOSTILE = st.text(
    alphabet=st.one_of(
        st.sampled_from("\t\n\r\x1b\x7f\x85\x9b\x9d\u2028 a😀я"),
        st.characters(codec="utf-8"),
    ),
    max_size=30,
)


def _raw_controls(text: str) -> set[str]:
    return {char for char in text if ord(char) in CONTROLS}


CELLS = st.none() | st.integers() | HOSTILE


@settings(
    max_examples=300, derandomize=True, deadline=None, suppress_health_check=FIXTURES_OK
)
@given(rows=st.lists(st.lists(CELLS, min_size=1, max_size=6), max_size=6))
def test_plain_output_keeps_one_line_per_row_and_one_cell_per_column(rows, capsys):
    """The TSV sanitizing fixes: no cell can forge a column or a row."""
    capsys.readouterr()

    output.emit_plain(rows)

    out = capsys.readouterr().out
    lines = out.split("\n")[:-1]
    assert len(lines) == len(rows)
    for line, row in zip(lines, rows, strict=True):
        assert line.count("\t") == len(row) - 1
        assert not _raw_controls(line.replace("\t", ""))


def _message(message_id, text, first, last):
    return ns(
        id=message_id,
        date=dt.datetime(2026, 7, 6, 10, 0, tzinfo=dt.UTC),
        sender_id=111,
        sender=ns(first_name=first, last_name=last),
        text=text,
        media=None,
        reply_to_msg_id=None,
    )


def _read(monkeypatch, capsys, messages, title, mode):
    fake = FakeClient(messages=messages, entities={"@chan": ns(id=5, title=title)})
    make_session_fake(monkeypatch, fake)
    capsys.readouterr()
    assert main(["read", "@chan", mode]) == 0
    return capsys.readouterr().out


AUTHORED = st.lists(st.tuples(HOSTILE, HOSTILE, st.none() | HOSTILE), max_size=5)


@settings(
    max_examples=150, derandomize=True, deadline=None, suppress_health_check=FIXTURES_OK
)
@given(authored=AUTHORED, title=HOSTILE)
def test_read_plain_rows_cannot_be_forged_by_message_or_sender_text(
    authored, title, config_env, monkeypatch, capsys
):
    """The read/search TSV fixes, at the CLI: columns are the writer's."""
    columns = _read(
        monkeypatch, capsys, [_message(1, "plain", "A", None)], "T", "--plain"
    ).count("\t")
    messages = [
        _message(index + 1, text, first, last)
        for index, (text, first, last) in enumerate(authored)
    ]

    out = _read(monkeypatch, capsys, messages, title, "--plain")

    lines = out.split("\n")[:-1]
    assert len(lines) == len(messages)
    for line in lines:
        assert line.count("\t") == columns
        assert not _raw_controls(line.replace("\t", ""))
