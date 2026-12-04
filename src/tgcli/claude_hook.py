"""`tg hook claude-code`: Claude Code's PreToolUse hook for Bash commands.

Claude Code runs it before every Bash command, with the call as JSON on
stdin. When the command commits a tg preview, the hook answers `ask` with the
stored preview as the reason, so the owner approves the exact write in Claude
Code's permission prompt. A commit whose preview cannot be shown (a shell
variable for its id, an unknown or expired preview, a command tg cannot read)
is asked too, with the reason. Any other command gets no answer and runs as it
would without the hook.

The hook never answers allow or deny, opens no Telegram session, writes no
state, and always exits 0. `tg` runs it before its parser (`keep.entrypoint`):
a command without `--commit` costs one stdin read and no journal row.

It reads the command the way a shell splits it, conservatively: `tg` counts in
command position, after variable assignments, `_KEYWORDS` and `_LAUNCHERS`
(programs that run a command given after their own options, such as `env` or
`uv run`), in `&&`/`;`/`|` chains, subshells, `$(...)`, backticks, `sh -c` and
`eval`. Commands hidden in files, functions defined elsewhere, `ssh`, or other
programs are not seen. `HANDSHAKE_KINDS` mirrors `preview_commit.HANDSHAKES`
(a test keeps them equal), which this module cannot import without Telethon.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shlex
import sys
from collections.abc import Generator, Iterator
from dataclasses import dataclass

HANDSHAKE_KINDS = {
    "send": "send",
    "edit": "edit",
    "delete": "delete",
    "forward": "forward",
    "clone init": "clone-init",
}
WHAT = {
    "send": "отправить сообщение",
    "edit": "изменить сообщение",
    "delete": "удалить сообщение",
    "forward": "переслать сообщение",
    "clone init": "создать копию чата",
}

_PREVIEW_ID = re.compile(r"p_[A-Za-z0-9_-]+")
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_REDIRECT_FD = re.compile(r"(?<![^\s;&|()])\d+(?=[<>])")
_HEREDOC = re.compile(r"(?<!<)<<(?!<)(-?)[ \t]*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\2")
_SHELL_FEED = re.compile(r"(^|[\s|;&(])(sh|bash|zsh|dash|ksh)(\s|$)")
_PUNCTUATION = ";&|()<>\n`"
_COMMENT = re.compile(r"(?m)(?:^|(?<=\s))#.*$")

_KEYWORDS = frozenset({"if", "then", "else", "elif", "do", "while", "until", "!", "{"})
_LAUNCHERS = frozenset(
    {
        "env",
        "command",
        "builtin",
        "exec",
        "time",
        "nohup",
        "nice",
        "timeout",
        "gtimeout",
        "caffeinate",
        "stdbuf",
        "sudo",
        "doas",
        "xargs",
        "find",
        "watch",
        "uv",
        "uvx",
        "op",
        "op-agent",
    }
)
_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh"})
_MAX_DEPTH = 4


@dataclass(frozen=True)
class Commit:
    """One `tg ... --commit ID` found in the command."""

    command: str
    preview_id: str
    account: str | None
    env: dict[str, str]


@dataclass(frozen=True)
class Unreadable:
    """A `tg` call with `--commit` that tg's own parser rejects."""


Finding = Commit | Unreadable


def main() -> int:
    """Answer one hook call from stdin; the entry point `tg` runs."""
    stream = getattr(sys.stdin, "buffer", None)
    raw = sys.stdin.read() if stream is None else stream.read().decode(errors="replace")
    answer = decide(raw)
    if answer is not None:
        sys.stdout.write(answer + "\n")
    return 0


def run(args) -> dict:
    """The same hook as a registered command, for `tg [flags] hook claude-code`."""
    main()
    return {}


def decide(raw: str) -> str | None:
    """Claude Code's hook output for one PreToolUse call, or None for none.

    Once the command carries `--commit`, any failure still answers `ask`: a
    lost answer would let the commit run unasked.
    """
    command = _bash_command(raw)
    if command is None or "--commit" not in command:
        return None
    try:
        reason = _reason(command)
    except Exception as err:
        reason = (
            "Похоже на запись в Telegram, но tg не смог её проверить"
            f" ({type(err).__name__}), поэтому текст не показан."
        )
    if reason is None:
        return None
    return json.dumps(
        {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "ask",
                "permissionDecisionReason": reason,
            }
        }
    )


def _bash_command(raw: str) -> str | None:
    try:
        call = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(call, dict) or call.get("tool_name") != "Bash":
        return None
    tool_input = call.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    command = tool_input.get("command")
    return command if isinstance(command, str) else None


def _reason(command: str) -> str | None:
    findings: list[Finding] = []
    for finding in scan(command):
        if finding not in findings:
            findings.append(finding)
    if not findings:
        return None
    return " ‖ ".join(_describe(finding) for finding in findings)


def scan(command: str, depth: int = 0) -> list[Finding]:
    """Every tg commit in a shell command, in the order it appears."""
    text, fed = _without_heredocs(command.replace("\\\n", " "))
    findings: list[Finding] = []
    for body in fed:
        findings.extend(_nested(body, depth))
    try:
        words = _words(_REDIRECT_FD.sub("", text))
    except ValueError:
        try:
            words = _words(_REDIRECT_FD.sub("", _COMMENT.sub("", text)))
        except ValueError:
            return [*findings, Unreadable()] if _names_tg(text) else findings
    for simple in _simple_commands(words):
        findings.extend(_scan_simple(simple, depth))
    return findings


def _nested(text: str, depth: int) -> list[Finding]:
    if depth >= _MAX_DEPTH or "--commit" not in text:
        return []
    return scan(text, depth + 1)


def _without_heredocs(text: str) -> tuple[str, list[str]]:
    """The command without its here-document bodies, and the bodies a shell
    reads as commands (`bash <<EOF`). A `<<` with no closing line is kept."""
    lines = text.split("\n")
    kept: list[str] = []
    fed: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        kept.append(line)
        index += 1
        for match in _HEREDOC.finditer(line):
            strip_tabs, delimiter = match.group(1), match.group(3)
            end = next(
                (
                    at
                    for at in range(index, len(lines))
                    if (lines[at].lstrip("\t") if strip_tabs else lines[at])
                    == delimiter
                ),
                None,
            )
            if end is None:
                continue
            if _SHELL_FEED.search(line[: match.start()]):
                fed.append("\n".join(lines[index:end]))
            index = end + 1
    return "\n".join(kept), fed


def _words(text: str) -> list[str]:
    lexer = shlex.shlex(text, posix=True, punctuation_chars=_PUNCTUATION)
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    return list(lexer)


def _simple_commands(words: list[str]) -> Iterator[list[str]]:
    """Split shell words at operators; drop redirections and their targets,
    and comments up to the end of their line."""
    current: list[str] = []
    skip_target = False
    comment = False
    for word in words:
        operator = bool(word) and set(word) <= set(_PUNCTUATION)
        if comment and not (operator and "\n" in word):
            continue
        comment = False
        if skip_target:
            skip_target = False
            continue
        if word.startswith("#"):
            comment = True
            continue
        if operator:
            if set(word) <= set("<>&") and set(word) & set("<>"):
                skip_target = True
                continue
            if current:
                yield current
            current = []
            continue
        current.append(word)
    if current:
        yield current


def _scan_simple(words: list[str], depth: int) -> list[Finding]:
    findings: list[Finding] = []
    for word in words:
        if "$(" in word or "`" in word:
            findings.extend(_nested(word, depth))
    start = 0
    while start < len(words) and (
        words[start] in _KEYWORDS or _ASSIGNMENT.match(words[start])
    ):
        start += 1
    if start == len(words):
        return findings
    heads = [start]
    if _program(words[start]) in _LAUNCHERS:
        heads = list(range(start, len(words)))
    unreadable = False
    for head in heads:
        program = _program(words[head])
        rest = words[head + 1 :]
        if program in _SHELLS:
            findings.extend(_shell_script(rest, depth))
        elif program == "eval":
            findings.extend(_nested(" ".join(rest), depth))
        elif program == "tg":
            found = _tg_commit(rest, _environment(words[:head]))
            if isinstance(found, Commit):
                findings.append(found)
                return findings
            unreadable = unreadable or found is not None
    if unreadable:
        findings.append(Unreadable())
    return findings


def _program(word: str) -> str:
    return word.rsplit("/", 1)[-1]


def _shell_script(argv: list[str], depth: int) -> list[Finding]:
    """The `-c` script of `sh -c SCRIPT`, `bash -lc SCRIPT` and the like."""
    for at, word in enumerate(argv):
        if not word.startswith("-") or word.startswith("--"):
            break
        if "c" in word[1:] and at + 1 < len(argv):
            return _nested(argv[at + 1], depth)
    return []


def _environment(words: list[str]) -> dict[str, str]:
    """`TGCLI_*` variables assigned before the `tg` word."""
    env: dict[str, str] = {}
    for word in words:
        if _ASSIGNMENT.match(word):
            name, value = word.split("=", 1)
            if name.startswith("TGCLI_"):
                env[name] = value
    return env


def _tg_commit(argv: list[str], env: dict[str, str]) -> Commit | Unreadable | None:
    """The commit `tg ARGV` would run, Unreadable when tg's parser rejects an
    ARGV that carries `--commit`, or None when it commits nothing (help and
    version exit 0 and write nothing)."""
    from tgcli.parser import command_key, shared_tree

    try:
        with (
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            args = shared_tree().parse_args(argv)
    except SystemExit as stop:
        if stop.code == 0:
            return None
        if any(word == "--commit" or word.startswith("--commit=") for word in argv):
            return Unreadable()
        return None
    command = command_key(args)
    preview_id = getattr(args, "commit", None)
    if command not in HANDSHAKE_KINDS or preview_id is None:
        return None
    return Commit(command, preview_id, getattr(args, "account", None), env)


def _names_tg(text: str) -> bool:
    return re.search(r"(^|[^\w.-])tg($|[^\w.-])", text) is not None


def _describe(finding: Finding) -> str:
    if isinstance(finding, Unreadable):
        return (
            "Похоже на запись в Telegram, но tg не разобрал команду,"
            " поэтому текст не показан."
        )
    what = WHAT[finding.command]
    if not _PREVIEW_ID.fullmatch(finding.preview_id):
        return _unshown(what, "id превью передан не буквально, а через переменную")
    if any(("$" in value or "`" in value) for value in finding.env.values()):
        return _unshown(what, "настройки TGCLI_ заданы выражениями шелла")
    from tgcli import commit_prompt, safety
    from tgcli.errors import PolicyError

    with _tgcli_env(finding.env):
        try:
            payload = safety.begin_commit(
                finding.preview_id, expected_kind=HANDSHAKE_KINDS[finding.command]
            )
        except PolicyError as err:
            return _unshown(what, f"tg откажет: {err}")
        account = _account(finding.account)
        default = _default_account()
    return commit_prompt.render(payload, account, default).line()


def _unshown(what: str, why: str) -> str:
    return f"Telegram: {what}? Текст здесь не показать: {why}."


def _account(flag: str | None) -> str:
    """The account alias the commit runs on, as tg resolves it; never the raw
    flag, which an agent typed."""
    from tgcli.config import load_config, resolve_account
    from tgcli.errors import TgcliError

    try:
        return resolve_account(load_config(), flag).alias
    except (TgcliError, OSError):
        return "?"


def _default_account() -> str | None:
    """The config's default account: the card names any other one."""
    from tgcli.config import load_config
    from tgcli.errors import TgcliError

    try:
        return load_config().default_account
    except (TgcliError, OSError):
        return None


@contextlib.contextmanager
def _tgcli_env(env: dict[str, str]) -> Generator[None]:
    """Read state and config where the commit would, under its typed env."""
    saved = {name: os.environ.get(name) for name in env}
    os.environ.update(env)
    try:
        yield
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
