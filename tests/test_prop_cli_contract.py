"""Properties of one `tg` invocation, whatever fails and whatever argv holds.

Each fixed bug here was one example of a contract rule (CONTRACT §2, §4, §5,
§6) broken for some input nobody had tried: a traceback instead of an
envelope, a phone echoed by argparse, a socket timeout reported as the
`--timeout` deadline, flood fields on a non-flood journal row, a value such as
`-hi` exiting 0. The properties state the rule over generated failures and
generated argv.
"""

from __future__ import annotations

import argparse
import json
from contextlib import asynccontextmanager

from hypothesis import HealthCheck, given, settings, strategies as st
from telethon import errors as telethon_errors

from tgcli import cli, errors, registry, session
from tgcli.cli import main
from tgcli.parser import build_parser
from tgcli.state_paths import state_dir

FIXTURES_OK = [HealthCheck.function_scoped_fixture]
CONTROLS = {*range(0x00, 0x20), 0x7F, *range(0x80, 0xA0)}
JOURNAL_KEYS = {
    "timestamp",
    "command",
    "account",
    "role",
    "exit_code",
    "error",
    "error_site",
    "error_type",
    "duration_ms",
    "retry_after",
    "stop_reason",
}
MARKER = "zqxjv"
PHONE_CHARS = set("+0123456789 ()-.")
OWN = (errors.TgcliError, errors.ExportError)

PHONES = st.builds(
    lambda head, rest: "+" + head + "".join(sep + digit for sep, digit in rest),
    st.sampled_from("123456789"),
    st.lists(
        st.tuples(
            st.sampled_from(["", "", " ", "-", ".", " (", ") "]),
            st.sampled_from("0123456789"),
        ),
        min_size=6,
        max_size=12,
    ),
)
FREE_TEXT = st.text(
    alphabet=st.characters(codec="utf-8", exclude_characters="+"), max_size=40
)
MESSAGES = st.builds(
    lambda before, phone, after: (f"{before}{MARKER}{phone}x{after}", phone),
    FREE_TEXT,
    PHONES,
    FREE_TEXT,
)
SECONDS = st.integers(1, 100_000)


def _translated(kind):
    def build(text_and_phone):
        text, phone = text_and_phone
        return kind(text), kind.exit_code, kind.code, text, phone, None

    return MESSAGES.map(build)


def _untranslated(kind):
    def build(text_and_phone):
        text, phone = text_and_phone
        error = kind(text)
        return error, 1, "RUNTIME", str(error), phone, None

    return MESSAGES.map(build)


def _flood(kind):
    return SECONDS.map(
        lambda seconds: (
            kind(request=None, capture=seconds),
            5,
            "FLOOD_WAIT",
            None,
            None,
            seconds,
        )
    )


def _rate_limited(case):
    text_and_phone, seconds = case
    text, phone = text_and_phone
    error = errors.RateLimitError(text, retry_after=seconds)
    return error, 5, "FLOOD_WAIT", text, phone, seconds


FAILURES = st.one_of(
    _translated(errors.PolicyError),
    _translated(errors.ConfigError),
    _translated(errors.NotFoundError),
    _translated(errors.TgcliError),
    _translated(errors.CommandTimeoutError),
    st.tuples(MESSAGES, SECONDS).map(_rate_limited),
    _flood(telethon_errors.FloodWaitError),
    _flood(telethon_errors.FloodPremiumWaitError),
    _flood(telethon_errors.TakeoutInitDelayError),
    _untranslated(ConnectionError),
    _untranslated(TimeoutError),
    _untranslated(ValueError),
    _untranslated(KeyError),
    _untranslated(RuntimeError),
    st.just(
        (
            telethon_errors.ServerError(request=None, message="INTERNAL", code=500),
            1,
            "RUNTIME",
            None,
            None,
            None,
        )
    ),
    st.just((RuntimeError(), 1, "RUNTIME", "RuntimeError", None, None)),
)
READS = st.sampled_from(
    [
        ["dialogs"],
        ["read", "@chat"],
        ["search", "@chat", "word"],
        ["message", "@chat", "7"],
        ["info", "@chat"],
        ["resolve", "@chat"],
    ]
)


def _journal():
    path = state_dir() / "invocations.jsonl"
    if not path.exists():
        return [], ""
    text = path.read_text()
    return [json.loads(line) for line in text.splitlines()], text


def _fresh(capsys):
    (state_dir() / "invocations.jsonl").unlink(missing_ok=True)
    capsys.readouterr()


def _has_raw_control(text: str) -> bool:
    return any(ord(char) in CONTROLS for char in text)


@settings(
    max_examples=150, derandomize=True, deadline=None, suppress_health_check=FIXTURES_OK
)
@given(
    failure=FAILURES,
    argv=READS,
    mode=st.sampled_from(["--json", None]),
    verbose=st.booleans(),
)
def test_any_failure_is_one_envelope_its_exit_code_and_one_journal_row(
    failure, argv, mode, verbose, config_env, monkeypatch, capsys
):
    """ADR-0053, #332, #342, #350, #381, #428 and the journal flood fields.

    Whatever the session raises: the documented exit code, one JSON document
    on stdout mirrored as the last stderr line (or one sanitized `error:` line
    without --json), no traceback unless -v, the phone masked on both
    streams, and one journal row that carries the codes but not the text.
    """
    error, exit_code, code, text, phone, retry_after = failure

    @asynccontextmanager
    async def refuse(account, *, mutation_safe=False, role=None):
        raise error
        yield

    monkeypatch.setattr(session, "client", refuse)
    _fresh(capsys)
    flags = ([mode] if mode else []) + (["--verbose"] if verbose else [])

    assert main([*argv, *flags]) == exit_code

    out, err = capsys.readouterr()
    if phone is not None:
        assert phone not in out and phone not in err
    if not verbose:
        assert "Traceback" not in err
    if mode == "--json":
        assert out.endswith("\n") and out.count("\n") == 1
        assert not _has_raw_control(out[:-1])
        assert out in err if verbose else err.endswith(out)
        envelope = json.loads(out)["error"]
        assert envelope["code"] == code
        assert envelope.get("retry_after") == retry_after
        if phone is not None:
            before, _, rest = text.partition(MARKER)
            assert envelope["message"].startswith(before + MARKER)
            assert envelope["message"].endswith(rest.removeprefix(phone))
        elif text is not None:
            assert envelope["message"] == text
    else:
        assert out == ""
        if not verbose:
            assert err.startswith("error: ") and err.endswith("\n")
            assert not _has_raw_control(err[:-1])

    rows, journal_text = _journal()
    assert len(rows) == 1
    (row,) = rows
    assert set(row) <= JOURNAL_KEYS
    assert row["exit_code"] == exit_code
    assert row["error"] == code
    assert row.get("retry_after") == retry_after
    assert ("error_type" in row) == (code == "RUNTIME" and type(error) not in OWN)
    assert MARKER not in journal_text


def _refuse(args, spec):
    raise errors.PolicyError("the generated command was not run")


def _leaves(parser, path=()):
    subparsers = [
        action
        for action in parser._actions
        if isinstance(action, argparse._SubParsersAction)
    ]
    if not subparsers:
        options = sorted(
            option for action in parser._actions for option in action.option_strings
        )
        return [(list(path), options)]
    found = []
    for name, child in subparsers[0].choices.items():
        found.extend(_leaves(child, (*path, name)))
    return found


LEAVES = _leaves(build_parser())
VALUES = st.one_of(
    PHONES,
    st.text(max_size=8),
    st.integers(-(2**40), 2**40).map(str),
    st.sampled_from(
        ["-hi", "-h", "--help", "--version", "--", "-", "", "nan", "inf", "-inf"]
        + ["0", "-1", "1e-9", "2026-01-02", "@chat", "--c", "--w", "--commit"]
    ),
)


@st.composite
def argvs(draw):
    path, options = draw(st.sampled_from(LEAVES))
    tail = draw(st.lists(st.one_of(st.sampled_from(options), VALUES), max_size=7))
    cut = draw(st.integers(0, len(path)))
    return [*path[:cut], *tail] if draw(st.booleans()) else [*path, *tail]


@settings(
    max_examples=400, derandomize=True, deadline=None, suppress_health_check=FIXTURES_OK
)
@given(argv=argvs())
def test_any_argv_ends_in_a_contract_exit_code(argv, monkeypatch, capsys):
    """The parser contract, `-hi`, ADR-0053 and #342, over generated argv.

    The command body is replaced by a refusal, because a generated `tg run`
    or `tg setup` must not run: this is parsing and preflight only. Whatever
    argv holds, the run ends in a documented exit code; exits 0 only for an
    exact help token; journals one row exactly when a command was parsed;
    owes `--json` its one document; never prints a traceback; and never
    echoes a phone.
    """
    monkeypatch.setattr(cli, "_execute", _refuse)
    _fresh(capsys)

    exit_code = main(list(argv))

    out, err = capsys.readouterr()
    rows, _ = _journal()
    assert exit_code in {0, 1, 2, 3}
    assert "Traceback" not in err
    for token in argv:
        if token[:1] == "+" and len(token) > 7 and set(token) <= PHONE_CHARS:
            assert token not in out and token not in err
    assert len(rows) <= 1
    if rows:
        (row,) = rows
        assert set(row) <= JOURNAL_KEYS
        assert row["command"] in registry.COMMANDS
        assert row["exit_code"] == exit_code != 0
        assert row["error"] in {"BLOCKED", "CONFIG", "USAGE", "RUNTIME"}
        if "--json" in argv:
            assert out.count("\n") == 1
            assert json.loads(out)["error"]["code"] == row["error"]
    elif exit_code == 0:
        assert cli.HELP_TOKENS.intersection(argv)
    else:
        assert exit_code == 1 and out == "" and err != ""


NOT_A_DATE = st.text(max_size=12).filter(
    lambda value: not value[:1].isdigit() and not value.startswith("-")
)
USAGE_ERRORS = st.one_of(
    st.tuples(
        st.sampled_from(["read", "media manifest", "media download"]),
        st.sampled_from(["--since"]),
        NOT_A_DATE,
    ).map(lambda case: [*case[0].split(), "@chat", case[1], case[2]]),
    st.tuples(st.sampled_from(["--until"]), NOT_A_DATE).map(
        lambda case: ["read", "@chat", *case]
    ),
    st.sampled_from(
        [
            ["search", "@chat"],
            ["search", "--all"],
            ["search", "--all", "one", "two"],
            ["search", "--all", "word", "--from", "@user"],
            ["search", "--all", "word", "--since", "2026-01-02"],
        ]
    ),
)


@settings(
    max_examples=100, derandomize=True, deadline=None, suppress_health_check=FIXTURES_OK
)
@given(argv=USAGE_ERRORS, json_first=st.booleans())
def test_a_usage_error_found_after_parsing_is_still_one_json_document(
    argv, json_first, monkeypatch, capsys
):
    """CONTRACT §4: misuse found once `--json` is known owes its envelope."""
    monkeypatch.setattr(cli, "_execute", _refuse)
    _fresh(capsys)

    exit_code = main(["--json", *argv] if json_first else [*argv, "--json"])

    out, err = capsys.readouterr()
    assert exit_code == 1
    assert out.count("\n") == 1 and err.endswith(out)
    assert json.loads(out)["error"]["code"] == "USAGE"
    (row,) = _journal()[0]
    assert (row["exit_code"], row["error"]) == (1, "USAGE")


def _parsers(parser):
    yield parser
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for child in action.choices.values():
                yield from _parsers(child)


def test_no_parser_in_the_tree_accepts_an_abbreviated_option():
    """CONTRACT §3: `--c` must never reach `--confirm`, on any command."""
    assert all(not parser.allow_abbrev for parser in _parsers(build_parser()))
