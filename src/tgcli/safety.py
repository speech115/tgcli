"""Local safety gates and audit records for mutations."""

import json
from contextvars import ContextVar, Token
from datetime import UTC, datetime
from pathlib import Path

from tgcli import env
from tgcli.errors import ConfigError, PolicyError
from tgcli.state_paths import (
    ensure_state_dir,
    open_private_append,
    restrict_file,
    state_dir,
)

_AUDIT_ROLE: ContextVar[str | None] = ContextVar("tgcli_audit_role", default=None)


def set_audit_role(role: str | None) -> Token:
    return _AUDIT_ROLE.set(role)


def reset_audit_role(token: Token) -> None:
    _AUDIT_ROLE.reset(token)


_ON = frozenset({"1", "true", "yes", "on"})
_OFF = frozenset({"", "0", "false", "no", "off"})


def env_flag(name: str) -> bool:
    """A kill-switch variable such as `TGCLI_READONLY`, read fail-closed.

    Only an exact `1` used to count, so `true` or ` 1` silently turned the
    protection off. Any other spelling than the accepted ones is a config
    error rather than a guess either way.
    """
    raw = env.get(name)
    if raw is None:
        return False
    value = raw.strip().lower()
    if value in _ON:
        return True
    if value in _OFF:
        return False
    raise ConfigError(
        f"{name}={raw!r} is not a recognized value; "
        "use 1/true/yes/on to enable or 0/false/no/off (or unset) to disable"
    )


def readonly_env() -> bool:
    return env_flag("TGCLI_READONLY")


def no_send_env() -> bool:
    return env_flag("TGCLI_NO_SEND")


def enforce_mutation_allowed(readonly: bool) -> None:
    """Block a mutation before configuration, sessions, or network work."""
    if readonly or readonly_env():
        raise PolicyError("mutation blocked by readonly mode")
    if no_send_env():
        raise PolicyError("mutation blocked by TGCLI_NO_SEND")


def enforce_local_mutation_allowed(readonly: bool) -> None:
    """Block a local-state mutation.

    `TGCLI_NO_SEND` deliberately does not apply: it guards Telegram sends, and
    housekeeping under the state root reaches no network.
    """
    if readonly or readonly_env():
        raise PolicyError("mutation blocked by readonly mode")


def audit_path() -> Path:
    return state_dir() / "audit.jsonl"


def append_audit(action: str, account: str, details: dict) -> None:
    record = {
        "timestamp": datetime.now(UTC).isoformat(),
        "action": action,
        "account": account,
        **details,
    }
    role = _AUDIT_ROLE.get()
    if role is not None:
        record["role"] = role
    path = audit_path()
    try:
        ensure_state_dir()
        with open_private_append(path) as handle:
            restrict_file(path)
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError as exc:
        raise PolicyError(f"cannot write audit record: {exc}") from exc
