"""Properties of the config, the kill switches and the files that hold secrets.

Fixed bugs generalised here: a `session =` stem that left `sessions/`, an
alias the loader accepted and later commands choked on, `TGCLI_READONLY=true`
silently turning the protection off, secret files created world-readable,
the phone written into a login attempt, an attempt file that crashed its
reader, and `accounts remove` cutting the wrong config text or leaving a
role's session key behind.
"""

from __future__ import annotations

import json
import os
import re
import tomllib
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from hypothesis import HealthCheck, example, given, settings, strategies as st

from tgcli import (
    atomic,
    cooldown,
    desktop,
    invocations,
    login_state,
    safety,
    session,
)
from tgcli.cli import main
from tgcli.clone import state as clone_state
from tgcli.config import Account, load_config
from tgcli.errors import ConfigError, NotFoundError
from tgcli.state_paths import state_dir

FIXTURES_OK = [HealthCheck.function_scoped_fixture]
SECRET = "hash0secret0marker"
HOSTILE_STEMS = st.one_of(
    st.sampled_from(
        ["..", "../x", "a/b", "/abs", "a\\b", "-x", "a@b", "", "x\x00y", "ok", "Ok"]
        + ["a..b", ".", "~", "a b", "ё", "a\nb", "sessions/../../x"]
    ),
    st.text(max_size=8),
)
ALIASES = st.one_of(
    st.from_regex(r"[A-Za-z0-9_-]{1,6}", fullmatch=True),
    st.sampled_from(["a b", "x@y", "a.b", "", "ё", "a/b", "..", "main"]),
)


def _toml_string(value: str) -> str:
    escaped = "".join(
        f"\\u{ord(char):04x}"
        if ord(char) < 0x20 or ord(char) == 0x7F or char in '"\\'
        else char
        for char in value
    )
    return f'"{escaped}"'


def _config_text(accounts: dict[str, str | None]) -> str:
    lines = []
    for alias, stem in accounts.items():
        lines += [
            f"[accounts.{_toml_string(alias)}]",
            "api_id = 1",
            f'api_hash = "{SECRET}"',
        ]
        if stem is not None:
            lines.append(f"session = {_toml_string(stem)}")
    return "\n".join(lines) + "\n"


@settings(
    max_examples=300, derandomize=True, deadline=None, suppress_health_check=FIXTURES_OK
)
@given(accounts=st.dictionaries(ALIASES, st.none() | HOSTILE_STEMS, max_size=4))
@example(accounts={"main": None, "other": "main@work"})
def test_a_config_loads_only_with_safe_aliases_and_sessions_inside_the_state_root(
    accounts, tmp_path, monkeypatch, capsys
):
    """ADR-0098, ADR-0100, the case-collision rule: load or exit 3, and a
    loaded config can never name a session file outside `sessions/`."""
    path = tmp_path / "config.toml"
    path.write_text(_config_text(accounts), encoding="utf-8")
    monkeypatch.setenv("TGCLI_CONFIG", str(path))
    capsys.readouterr()

    code = main(["accounts", "list", "--json"])

    out = capsys.readouterr().out
    assert SECRET not in out
    if code != 0:
        assert code == 3 and json.loads(out)["error"]["code"] == "CONFIG"
        return
    loaded = load_config().accounts
    sessions = (state_dir() / "sessions").resolve()
    stems = set()
    written = []
    for alias, account in loaded.items():
        assert re.fullmatch(r"[A-Za-z0-9_-]+", alias)
        assert session.session_path(account).resolve().parent == sessions
        assert session.session_path(account, "work").resolve().parent == sessions
        stems.add(account.session.casefold())
        session.session_path(account).parent.mkdir(parents=True, exist_ok=True)
        if _filesystem_takes(session.session_path(account)):
            written.append(session.session_path(account))
    assert len(stems) == len(loaded) == len(accounts)
    assert all(session.list_roles(account) == [] for account in loaded.values())
    for path in written:
        path.unlink()


def _filesystem_takes(path: Path) -> bool:
    """APFS refuses names with code points it does not know; ext4 takes any."""
    try:
        path.write_bytes(b"key")
    except OSError:
        return False
    return True


@settings(max_examples=300, derandomize=True, deadline=None)
@given(stem=HOSTILE_STEMS, role=st.none() | st.sampled_from(["work", "Job_2"]))
def test_an_account_built_by_hand_cannot_point_outside_sessions(stem, role):
    """Defense in depth: no config validation stands before this caller."""
    account = Account(alias="main", api_id=1, api_hash="h", session=stem)
    try:
        path = session.session_path(account, role)
    except (ConfigError, ValueError):
        return
    assert path.resolve().parent == (state_dir() / "sessions").resolve()


ON = ["1", "true", "yes", "on"]
OFF = ["", "0", "false", "no", "off"]
PADDING = st.sampled_from(["", " ", "\t", "  "])


def _spelled(words):
    return st.builds(
        lambda left, word, upper, right: (
            left
            + "".join(c.upper() if u else c for c, u in zip(word, upper, strict=False))
            + right
        ),
        PADDING,
        st.sampled_from(words),
        st.lists(st.booleans(), min_size=5, max_size=5),
        PADDING,
    )


SWITCH_VALUES = st.one_of(
    _spelled(ON).map(lambda value: (value, "on")),
    _spelled(OFF).map(lambda value: (value, "off")),
    st.text(alphabet="01tfynoe xу2", max_size=5)
    .filter(lambda value: value.strip().lower() not in ON + OFF)
    .map(lambda value: (value, "unknown")),
)
GATED = st.sampled_from(
    [
        (["clone", "sync", "@source"], {"TGCLI_READONLY", "TGCLI_NO_SEND"}),
        (["send", "--commit", "p_none"], {"TGCLI_READONLY", "TGCLI_NO_SEND"}),
        (["archive", "add", "@chat"], {"TGCLI_READONLY"}),
        (["archive", "sync"], {"TGCLI_READONLY"}),
    ]
)


@settings(
    max_examples=300, derandomize=True, deadline=None, suppress_health_check=FIXTURES_OK
)
@given(
    switch=SWITCH_VALUES,
    variable=st.sampled_from(["TGCLI_READONLY", "TGCLI_NO_SEND"]),
    gated=GATED,
)
def test_a_kill_switch_is_never_read_as_off_unless_it_says_off(
    switch, variable, gated, config_env, monkeypatch, capsys
):
    """CONTRACT §1: `true`, ` 1`, `YES` block like `1`; anything unknown is
    exit 3, never a guess. Only an explicit off lets a write reach a session."""
    value, meaning = switch
    argv, consults = gated
    opened = []

    @asynccontextmanager
    async def record(account, *, mutation_safe=False, role=None):
        opened.append(account)
        raise ConnectionError("reached the session")
        yield

    monkeypatch.setattr(session, "client", record)
    for name in ("TGCLI_READONLY", "TGCLI_NO_SEND"):
        monkeypatch.delenv(name, raising=False)
    unset = main([*argv, "--json"])
    reached = len(opened)
    opened.clear()
    monkeypatch.setenv(variable, value)

    code = main([*argv, "--json"])

    capsys.readouterr()
    if variable not in consults or meaning == "off":
        assert (code, len(opened)) == (unset, reached)
        return
    assert not opened
    assert code == (2 if meaning == "on" else 3)


def _modes(root: Path) -> list[tuple[str, int]]:
    return [
        (str(path.relative_to(root)), path.stat().st_mode & 0o777)
        for path in [root, *root.rglob("*")]
    ]


def _write_preview():
    made = safety.create_preview({"kind": "send", "text": "x"})
    safety.begin_commit(made["preview_id"])
    safety.mark_attempted(made["preview_id"])
    safety.release_commit_locks()


def _finish_preview():
    made = safety.create_preview({"kind": "send", "text": "x"})
    safety.begin_commit(made["preview_id"])
    safety.finish_commit(made["preview_id"])


def _write_login():
    attempt = login_state.create_attempt("main", "phone", api_id=1, api_hash="h")
    login_state.save_phone(attempt["login_id"], "+79990001122")
    login_state.update_attempt(attempt["login_id"], phone_code_hash="x")


def _write_clone():
    clone_state.save(
        clone_state.CloneState.new(
            account_user_id=1, source_peer_id=2, source_title="S"
        )
    )


WRITERS = {
    "preview": _write_preview,
    "used preview": _finish_preview,
    "audit": lambda: safety.append_audit("send", "main", {"preview_id": "p"}),
    "journal": lambda: invocations.log_invocation(
        command="read", exit_code=0, duration_ms=1
    ),
    "cooldown": lambda: cooldown.record(cooldown.cooldown_path("main"), 7, 60),
    "login": _write_login,
    "clone": _write_clone,
}


@settings(
    max_examples=120, derandomize=True, deadline=None, suppress_health_check=FIXTURES_OK
)
@given(
    umask=st.sampled_from([0o000, 0o002, 0o022, 0o027, 0o077]),
    writers=st.lists(st.sampled_from(sorted(WRITERS)), min_size=1, max_size=6),
    loose=st.booleans(),
)
def test_everything_under_the_state_root_stays_private_under_any_umask(
    umask, writers, loose, tmp_path_factory, monkeypatch
):
    """#414 and the 0600 preview fix: a session, a phone, an api_hash or a
    preview is never readable by another user, whoever wrote it first."""
    root = tmp_path_factory.mktemp("state")
    monkeypatch.setenv("TGCLI_STATE_DIR", str(root))
    if loose:
        os.chmod(root, 0o755)
    previous = os.umask(umask)
    try:
        for name in writers:
            WRITERS[name]()
    finally:
        os.umask(previous)

    for name, mode in _modes(root):
        expected = 0o700 if (root / name).is_dir() else 0o600
        assert mode == expected, (name, oct(mode))


JSON_SCALARS = st.none() | st.booleans() | st.integers() | st.text(max_size=12)
STAMPS = st.one_of(
    JSON_SCALARS,
    st.datetimes(min_value=datetime(2000, 1, 1), max_value=datetime(2100, 1, 1)).map(
        lambda moment: moment.isoformat()
    ),
    st.datetimes(
        min_value=datetime(2000, 1, 1),
        max_value=datetime(2100, 1, 1),
        timezones=st.sampled_from([UTC]),
    ).map(lambda moment: moment.isoformat()),
)
ATTEMPT_FILES = st.one_of(
    st.text(max_size=30).map(str.encode),
    st.binary(max_size=30),
    st.recursive(
        JSON_SCALARS, lambda inner: st.lists(inner, max_size=3), max_leaves=4
    ).map(lambda value: json.dumps(value).encode()),
    st.fixed_dictionaries({"alias": st.just("main")}, optional={"expires_at": STAMPS})
    .map(json.dumps)
    .map(str.encode),
)
NOW = datetime(2050, 1, 1, tzinfo=UTC)


@settings(max_examples=400, derandomize=True, deadline=None)
@given(content=ATTEMPT_FILES)
def test_any_login_attempt_file_reads_as_an_attempt_or_as_not_found(content):
    """The naive-stamp crash, and "a read never deletes": whatever is on
    disk, a still-valid attempt is returned and nothing is removed."""
    path = login_state.logins_dir() / "l_abc.json"
    path.write_bytes(content)

    try:
        record = login_state.load_attempt("l_abc", now=NOW)
    except NotFoundError:
        record = None

    assert path.read_bytes() == content
    if record is not None:
        assert datetime.fromisoformat(record["expires_at"]) > NOW


PHONES = st.builds(
    lambda head, rest: "+" + head + rest,
    st.sampled_from("123456789"),
    st.text(alphabet="0123456789", min_size=9, max_size=13),
)


@settings(
    max_examples=60, derandomize=True, deadline=None, suppress_health_check=FIXTURES_OK
)
@given(phone=PHONES, alias=st.from_regex(r"new[a-z0-9]{0,5}", fullmatch=True))
def test_a_started_login_keeps_the_phone_out_of_everything_but_its_sidecar(
    phone, alias, tmp_path_factory, monkeypatch, capsys
):
    """3.0.6: the phone is in `<login>.phone` (0600) and nowhere else: not
    the attempt json, the journal, the audit log or either stream."""
    root = tmp_path_factory.mktemp("login")
    monkeypatch.setenv("TGCLI_STATE_DIR", str(root / "state"))
    (root / "config.toml").write_text('[accounts.main]\napi_id = 1\napi_hash = "h"\n')
    monkeypatch.setenv("TGCLI_CONFIG", str(root / "config.toml"))
    monkeypatch.setattr(desktop, "dialog_available", lambda: False)

    class Auth:
        async def connect(self):
            return None

        def is_connected(self):
            return True

        async def disconnect(self):
            return None

        async def send_code_request(self, number):
            assert number == phone
            return SimpleNamespace(phone_code_hash="hash-abc")

    def client(path, api_id, api_hash, **kwargs):
        Path(path).write_bytes(b"staged")
        return Auth()

    monkeypatch.setattr(session, "Client", client)
    capsys.readouterr()

    argv = ["accounts", "login", alias, "--phone", phone]
    code = main([*argv, "--api-id", "1", "--api-hash", "h", "--json"])

    out, err = capsys.readouterr()
    assert code == 0 and phone not in out + err
    holders = [
        path.suffix
        for path in (root / "state").rglob("*")
        if path.is_file() and phone.encode() in path.read_bytes()
    ]
    assert holders == [".phone"]


ALIAS = st.from_regex(r"[a-z][a-z0-9_-]{0,4}", fullmatch=True)
HARMLESS = [
    'note = "[accounts.{other}]"',
    "[accounts.{victim}.extra]\nkey = 1",
    "[accounts.{other}.extra]\nkey = 1",
    'note = "{victim}"',
]
HEADER_LOOKALIKES = [
    'note = """\n[accounts.{victim}]\napi_id = 9\n"""',
    'note = """\n[accounts.{other}]\napi_id = 9\n"""',
    'note = """\n[accounts.{victim}]\nlost\n[kept]\n"""',
]


@st.composite
def account_files(draw):
    aliases = draw(st.lists(ALIAS, min_size=2, max_size=4, unique=True))
    victim = draw(st.sampled_from(aliases))
    other = next(alias for alias in aliases if alias != victim)
    default = draw(st.sampled_from([None, *aliases]))
    traps = draw(st.permutations(HARMLESS + HEADER_LOOKALIKES + [""] * 6))
    blocks = [f'default_account = "{default}"'] if default else []
    for alias, trap in zip(aliases, traps, strict=False):
        extra = trap.format(victim=victim, other=other)
        blocks.append(f'[accounts.{alias}]\napi_id = 1\napi_hash = "h"\n{extra}')
    blocks.append('[archive]\nroot = "/tmp/archive"')
    keys = {
        f"{alias}{role}.session{backup}"
        for alias in aliases
        for role in draw(st.sets(st.sampled_from(["", "@work", "@job_2"])))
        for backup in draw(st.sets(st.sampled_from(["", ".bak"]), min_size=1))
    }
    clean = not set(traps[: len(aliases)]) & set(HEADER_LOOKALIKES)
    return "\n\n".join(blocks) + "\n", victim, default, sorted(keys), clean


@settings(
    max_examples=200, derandomize=True, deadline=None, suppress_health_check=FIXTURES_OK
)
@given(case=account_files(), keep=st.booleans())
def test_removing_an_account_takes_exactly_that_account_or_nothing(
    case, keep, tmp_path_factory, monkeypatch, capsys
):
    """#334, #348: after `accounts remove`, the config is the old one minus
    that alias and every session key of that alias is gone; a refusal leaves
    the config text and every key as they were, and happens only for the
    default account or a config the line scan cannot cut safely."""
    text, victim, default, keys, clean = case
    root = tmp_path_factory.mktemp("accounts")
    config = root / "config.toml"
    config.write_text(text)
    sessions = root / "state" / "sessions"
    sessions.mkdir(parents=True)
    for name in keys:
        (sessions / name).write_bytes(b"key")
    monkeypatch.setenv("TGCLI_CONFIG", str(config))
    monkeypatch.setenv("TGCLI_STATE_DIR", str(root / "state"))
    before = tomllib.loads(text)

    argv = ["accounts", "remove", victim, "--confirm", "--json"]
    code = main(argv + (["--keep-session"] if keep else []))

    capsys.readouterr()
    left = sorted(path.name for path in sessions.iterdir() if ".session" in path.name)
    if code != 0:
        assert code == (2 if victim == default else 3)
        assert victim == default or not clean
        assert config.read_text() == text and left == keys
        return
    after = tomllib.loads(config.read_text())
    del before["accounts"][victim]
    assert after == before
    mine = [name for name in keys if name.split(".session")[0].split("@")[0] == victim]
    assert left == (keys if keep else [name for name in keys if name not in mine])


SECONDS = st.integers(-5, 100_000)
METHODS = st.integers(1, 4)


@settings(
    max_examples=200, derandomize=True, deadline=None, suppress_health_check=FIXTURES_OK
)
@given(
    floods=st.lists(st.tuples(METHODS, SECONDS, st.integers(0, 50)), max_size=6),
    later=st.integers(0, 200_000),
)
def test_a_recorded_flood_holds_its_method_until_it_ends_and_no_other(
    floods, later, tmp_path_factory
):
    """#525: a long flood is remembered per method across commands; it never
    blocks another method and never outlives its own wait."""
    path = tmp_path_factory.mktemp("cooldowns") / "main.json"
    clock = 1_000_000.0
    ends: dict[int, float] = {}
    for method, seconds, gap in floods:
        clock += gap
        cooldown.record(path, method, seconds, now=clock)
        if seconds > 0:
            ends[method] = clock + seconds

    asked = clock + later
    for method in range(1, 6):
        left = cooldown.remaining(path, method, now=asked)
        end = ends.get(method, 0)
        if end <= asked:
            assert left is None
        else:
            assert end - asked <= left < end - asked + 1


@settings(max_examples=200, derandomize=True, deadline=None)
@given(content=st.binary(max_size=40) | st.text(max_size=40).map(str.encode))
def test_a_damaged_cooldown_file_never_stops_a_command(content, tmp_path_factory):
    path = tmp_path_factory.mktemp("cooldowns") / "main.json"
    path.write_bytes(content)

    left = cooldown.remaining(path, 7, now=0.0)
    cooldown.record(path, 7, 30, now=0.0)

    assert left is None or left > 0
    assert cooldown.remaining(path, 7, now=1.0) == 29


@settings(max_examples=100, derandomize=True, deadline=None)
@given(
    old=st.text(max_size=200),
    new=st.text(max_size=200),
    fail=st.sampled_from(["chmod", "fsync", "replace", None]),
)
def test_a_replaced_state_file_is_the_old_text_or_the_new_never_a_mix(
    old, new, fail, tmp_path_factory
):
    """ADR-0043: a writer that dies at any step leaves the old file whole
    and no temp file behind; a writer that returns left the new one."""
    directory = tmp_path_factory.mktemp("atomic")
    path = directory / "state.json"
    atomic.replace_text(path, old)
    patch = pytest.MonkeyPatch()
    if fail == "fsync":
        patch.setattr(atomic.os, "fsync", _raiser(OSError("disk full")))
    elif fail == "replace":
        patch.setattr(atomic.os, "replace", _raiser(KeyboardInterrupt()))
    elif fail == "chmod":
        patch.setattr(atomic.os, "chmod", _raiser(OSError("denied")))
    try:
        atomic.replace_text(path, new)
        written = True
    except (OSError, KeyboardInterrupt):
        written = False
    finally:
        patch.undo()

    assert written == (fail is None)
    with path.open(newline="") as handle:
        assert handle.read() == (new if written else old)
    assert [entry.name for entry in directory.iterdir()] == ["state.json"]
    assert path.stat().st_mode & 0o777 == 0o600


def _raiser(error):
    def fail(*args, **kwargs):
        raise error

    return fail
