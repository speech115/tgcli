"""Properties of what `tg` writes for text other Telegram users control.

The fixed bugs were single cases of two rules (CONTRACT §2, §5): a name with
a tab forged a TSV column, a C1 sequence reached the terminal through --json,
a phone survived in an error because it was written with spaces. The
properties hold the rules over generated text.
"""

from __future__ import annotations

import datetime as dt
import json

from hypothesis import HealthCheck, given, settings, strategies as st

from tests.conftest import FakeClient, make_session_fake, ns
from tgcli import output
from tgcli.cli import main
from tgcli.clone.progress import MEGABYTE, PROGRESS_EVERY_BYTES, SyncProgress
from tgcli.formatting import mask_phone, mask_phones_in_text

FIXTURES_OK = [HealthCheck.function_scoped_fixture]
CONTROLS = {*range(0x00, 0x20), 0x7F, *range(0x80, 0xA0)}
ANY_TEXT = st.text(alphabet=st.characters(codec="utf-8"), max_size=30)
HOSTILE = st.text(
    alphabet=st.one_of(
        st.sampled_from("\t\n\r\x1b\x7f\x85\x9b\x9d  a😀я"),
        st.characters(codec="utf-8"),
    ),
    max_size=30,
)
JSON_VALUES = st.recursive(
    st.none() | st.booleans() | st.integers() | HOSTILE,
    lambda children: (
        st.lists(children, max_size=4) | st.dictionaries(HOSTILE, children, max_size=4)
    ),
    max_leaves=12,
)


def _raw_controls(text: str) -> set[str]:
    return {char for char in text if ord(char) in CONTROLS}


@settings(
    max_examples=300, derandomize=True, deadline=None, suppress_health_check=FIXTURES_OK
)
@given(data=JSON_VALUES)
def test_json_output_is_one_line_that_parses_back_unchanged(data, capsys):
    """#381, #382: no raw control byte on stdout, and no value altered."""
    capsys.readouterr()

    output.emit_json(data)

    out = capsys.readouterr().out
    assert out.endswith("\n") and not _raw_controls(out[:-1])
    assert json.loads(out) == data
    assert all(char in out for char in "😀я" if char in json.dumps(data))


PHONES = st.builds(
    lambda head, rest: "+" + head + "".join(sep + digit for sep, digit in rest),
    st.sampled_from("123456789"),
    st.lists(
        st.tuples(
            st.sampled_from(["", "", " ", "-", ".", " (", ") ", "\t"]),
            st.sampled_from("0123456789"),
        ),
        min_size=6,
        max_size=13,
    ),
)
NO_PLUS = st.text(
    alphabet=st.characters(codec="utf-8", exclude_characters="+"), max_size=20
)


@settings(max_examples=300, derandomize=True, deadline=None)
@given(before=NO_PLUS, phone=PHONES, after=NO_PLUS)
def test_a_phone_in_any_surrounding_text_is_masked(before, phone, after):
    """#332, #342 and the RUNTIME envelope fix: display punctuation included."""
    masked = mask_phones_in_text(f"{before}{phone}x{after}")

    assert phone not in masked
    assert masked.startswith(before) and masked.endswith("x" + after)
    middle = masked[len(before) : len(masked) - len(after) - 1]
    assert sum(char.isdigit() for char in middle) <= 3
    assert mask_phones_in_text(masked) == masked


@settings(max_examples=300, derandomize=True, deadline=None)
@given(before=NO_PLUS, number=st.integers(0, 10**15), after=NO_PLUS)
def test_a_number_without_a_plus_is_left_alone(before, number, after):
    """A bare numeric id is not a phone: masking it would corrupt errors."""
    text = f"{before}{number}{after}"

    assert mask_phones_in_text(text) == text


@settings(max_examples=300, derandomize=True, deadline=None)
@given(phone=st.none() | st.text(alphabet="+0123456789 ()-", max_size=20))
def test_a_masked_phone_shows_at_most_its_two_ends(phone):
    masked = mask_phone(phone)

    assert "…" in masked or masked == ""
    shown = masked.replace("…", "")
    assert len(shown) <= 4
    if phone and len(phone) > 4:
        assert masked == f"{phone[:2]}…{phone[-2:]}"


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
def test_read_json_keeps_untrusted_text_verbatim_and_off_the_terminal(
    authored, title, config_env, monkeypatch, capsys
):
    """CONTRACT §5: the parsed text is the sent text; stdout holds no control."""
    messages = [
        _message(index + 1, text, first, last)
        for index, (text, first, last) in enumerate(authored)
    ]

    out = _read(monkeypatch, capsys, messages, title, "--json")

    assert out.count("\n") == 1 and not _raw_controls(out[:-1])
    data = json.loads(out)
    assert data["dialog"]["name"] == (title or "@chan")
    assert [row["text"] for row in data["messages"]] == [text for text, *_ in authored]


SIZES = st.none() | st.integers(1, 200 * MEGABYTE)
STEPS = st.lists(st.integers(0, 12 * MEGABYTE), min_size=1, max_size=40)


@settings(max_examples=200, derandomize=True, deadline=None)
@given(name=HOSTILE, direction=st.sampled_from(["download", "upload"]), steps=STEPS)
def test_a_transfer_line_is_plain_whatever_the_file_is_called(name, direction, steps):
    """CONTRACT §2: a file name is Telegram's; it cannot carry `\\r` or CSI."""
    lines = []
    report = SyncProgress(7, total=3, write=lines.append).transfer(name, direction)

    done = 0
    for step in steps:
        done += step
        report(done, None)

    assert len(lines) <= done // PROGRESS_EVERY_BYTES
    for line in lines:
        assert not _raw_controls(line)
        assert line.startswith("[sync 7] 0/~3 · reupload · ")


@settings(max_examples=200, derandomize=True, deadline=None)
@given(total=st.integers(1, 200 * MEGABYTE), steps=STEPS)
def test_a_finished_transfer_always_reports_its_last_byte(total, steps):
    lines = []
    report = SyncProgress(7, write=lines.append).transfer("file.bin", "download")

    done = 0
    for step in steps:
        done = min(done + step, total)
        report(done, total)
    report(total, total)

    assert lines[-1].endswith("(100%)")
    assert all(int(line.rsplit("(", 1)[1][:-2]) <= 100 for line in lines)
