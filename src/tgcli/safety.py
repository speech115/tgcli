"""Local safety gates, write previews, and audit records for mutations."""

import json
import os
import secrets
from contextvars import ContextVar, Token
from datetime import UTC, datetime, timedelta
from pathlib import Path

from tgcli import atomic
from tgcli.errors import ConfigError, PolicyError
from tgcli.state_paths import (
    ensure_state_dir,
    open_private_append,
    restrict_file,
    state_dir,
)

PREVIEW_TTL = timedelta(minutes=5)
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
    raw = os.environ.get(name)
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


def previews_dir() -> Path:
    return state_dir() / "previews"


def audit_path() -> Path:
    return state_dir() / "audit.jsonl"


def create_preview(payload: dict, *, now: datetime | None = None) -> dict:
    now = now or datetime.now(UTC)
    preview_id = f"p_{secrets.token_urlsafe(16)}"
    expires_at = now + PREVIEW_TTL
    record = {"payload": payload, "expires_at": expires_at.isoformat()}
    directory = ensure_state_dir("previews")
    prune_previews(now=now)
    path = directory / f"{preview_id}.json"
    atomic.replace_text(path, json.dumps(record))
    return {"preview_id": preview_id, "expires_at": record["expires_at"], **payload}


def _expires_at(record: dict) -> datetime:
    """The record's deadline, or a PolicyError.

    A naive or unparseable stamp (hand edit, older build) must not reach a
    comparison against an aware `now`: a preview whose expiry cannot be
    established is treated as unusable, never as a TypeError crash on the
    commit path.
    """
    try:
        expires = datetime.fromisoformat(record["expires_at"])
    except (KeyError, TypeError, ValueError):
        raise PolicyError("preview is already used or does not exist") from None
    if expires.tzinfo is None or expires.utcoffset() is None:
        raise PolicyError("preview is already used or does not exist")
    return expires


def _preview_path(preview_id: str) -> Path:
    if not preview_id.startswith("p_") or "/" in preview_id:
        raise PolicyError("preview is already used or does not exist")
    return previews_dir() / f"{preview_id}.json"


def begin_commit(
    preview_id: str,
    *,
    now: datetime | None = None,
    expected_kind: str | None = None,
) -> dict:
    """Return a live preview's payload; the file stays until finish_commit.

    No state is kept between begin and finish. Telegram is what remembers a
    delivered write: `send` and `forward` reuse the preview's random_id (a
    repeat answers RANDOM_ID_DUPLICATE), `edit` treats MESSAGE_NOT_MODIFIED
    as success, `delete` is idempotent, and `clone init` holds its own slot
    lock and re-adopts its destination by marker. So a commit that crashed
    may simply be run again, and two commits of one preview at once deliver
    one message.
    """
    path = _preview_path(preview_id)
    now = now or datetime.now(UTC)
    try:
        record = json.loads(path.read_text())
    except (FileNotFoundError, ValueError):
        raise PolicyError("preview is already used or does not exist") from None
    if not isinstance(record, dict) or not isinstance(record.get("payload"), dict):
        raise PolicyError("preview is already used or does not exist")
    if expected_kind is not None and record["payload"].get("kind") != expected_kind:
        raise PolicyError(f"preview does not match {expected_kind}")
    if now >= _expires_at(record):
        raise PolicyError("preview has expired")
    return record["payload"]


def mark_attempted(preview_id: str) -> None:
    """Record in the preview that its request may have reached Telegram."""
    path = _preview_path(preview_id)
    try:
        record = json.loads(path.read_text())
    except (FileNotFoundError, ValueError):
        return
    record["payload"]["attempted"] = True
    atomic.replace_text(path, json.dumps(record))


def finish_commit(preview_id: str) -> None:
    """Spend a committed preview: it can never commit again."""
    _preview_path(preview_id).unlink(missing_ok=True)


def prune_previews(*, now: datetime | None = None) -> None:
    """Drop preview files past their deadline, and leftovers of the older
    `.pending`/`.attempted`/`.used` bookkeeping."""
    now = now or datetime.now(UTC)
    cutoff = (now - PREVIEW_TTL).timestamp()
    try:
        paths = list(previews_dir().iterdir())
    except OSError:
        return
    for path in paths:
        try:
            if path.suffix != ".json" or path.stat().st_mtime < cutoff:
                path.unlink()
        except OSError:
            pass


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
