"""Read-only environment and session health checks."""

import stat
import sys
from pathlib import Path

import telethon

from tgcli import safety, session, state_paths
from tgcli.config import Config, default_config_path, resolve_account
from tgcli.output import note


def _writable(directory: Path) -> bool:
    probe = directory / ".doctor-probe"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        with probe.open("w"):
            pass
    except OSError:
        return False
    finally:
        try:
            probe.unlink()
        except OSError:
            pass
    return True


def _mode_ok(path: Path) -> bool:
    try:
        mode = path.stat().st_mode
    except OSError:
        return True
    return not bool(mode & (stat.S_IRWXG | stat.S_IRWXO))


def _audit_perms_ok() -> bool:
    path = safety.audit_path()
    if not path.exists():
        return True
    return _mode_ok(path)


def _config_perms_ok() -> bool:
    """`load_config` already tried to tighten it; this reports a failure."""
    return _mode_ok(default_config_path())


def _session_perms_ok(session_file: Path) -> bool:
    """Missing files are ok; a loose .session or .session.bak is not."""
    backup = Path(str(session_file) + ".bak")
    return _mode_ok(session_file) and _mode_ok(backup)


def _state_writable() -> bool:
    try:
        return _writable(state_paths.ensure_state_dir())
    except OSError:
        return False


def _state_size() -> int:
    root = state_paths.state_dir()
    if not root.exists():
        return 0
    total = 0
    for entry in root.rglob("*"):
        if entry.is_file():
            try:
                total += entry.stat().st_size
            except OSError:
                pass
    return total


def _runtime_fingerprint() -> dict[str, str]:
    """Identify the interpreter and Telethon build running this command."""
    return {
        "python": sys.executable,
        "python_version": sys.version.split()[0],
        "telethon": telethon.__version__,
        "aes": _aes_backend(),
    }


def _aes_backend() -> str:
    """The AES-IGE backend Telethon picked: cryptg, then OpenSSL, then pyaes.

    pyaes is pure Python and about 150x slower than cryptg on large media;
    `uv sync --extra fast` installs cryptg.
    """
    from telethon.crypto import aes

    if aes.cryptg is not None:
        return "cryptg"
    if aes.libssl.decrypt_ige:
        return "libssl"
    return "pyaes"


def _local_ok(checks: dict) -> bool:
    for key, value in checks.items():
        if key in ("error", "authorized", "state_size"):
            continue
        if value is False:
            return False
    return True


async def _check_role(account, role: str, *, connect: bool) -> dict:
    session_file = session.session_path(account, role=role)
    has_session_file = session_file.is_file()
    checks: dict = {
        "session_file": has_session_file,
        "lock_free": has_session_file and session.lock_free(session_file),
        "session_perms_ok": _session_perms_ok(session_file),
        "authorized": None,
    }
    user = None
    if connect:
        checks["authorized"] = False
        if checks["session_file"] and checks["lock_free"]:
            try:
                async with session.client(account, role=role) as tg:
                    me = await tg.get_me()
                    checks["authorized"] = me is not None
                    if me is not None:
                        user = {
                            "id": getattr(me, "id", None),
                            "username": getattr(me, "username", None),
                            "name": getattr(me, "first_name", None),
                        }
            except Exception as exc:
                checks["error"] = str(exc)
    ok = _local_ok(checks)
    if connect:
        ok = ok and bool(checks["authorized"])
    return {
        "name": role,
        "session": str(session_file),
        "checks": checks,
        "user": user,
        "ok": ok,
    }


async def check_account(account, *, connect: bool = False) -> dict:
    session_file = session.session_path(account)
    has_session_file = session_file.is_file()
    checks: dict = {
        "session_file": has_session_file,
        "lock_free": has_session_file and session.lock_free(session_file),
        "state_writable": _state_writable(),
        "audit_perms_ok": _audit_perms_ok(),
        "config_perms_ok": _config_perms_ok(),
        "session_perms_ok": _session_perms_ok(session_file),
        "state_size": _state_size(),
        "authorized": None,
    }
    user = None
    if connect:
        checks["authorized"] = False
        if checks["session_file"] and checks["lock_free"]:
            try:
                async with session.client(account) as tg:
                    me = await tg.get_me()
                    checks["authorized"] = me is not None
                    if me is not None:
                        user = {
                            "id": getattr(me, "id", None),
                            "username": getattr(me, "username", None),
                            "name": getattr(me, "first_name", None),
                        }
            except Exception as exc:
                checks["error"] = str(exc)
    roles = [
        await _check_role(account, role, connect=connect)
        for role in session.list_roles(account)
    ]
    ok = _local_ok(checks) and all(role["ok"] for role in roles)
    if connect:
        ok = ok and bool(checks["authorized"])
    return {
        "alias": account.alias,
        "session": str(session_file),
        "checks": checks,
        "user": user,
        "roles": roles,
        "ok": ok,
    }


async def run(
    config: Config,
    alias: str | None = None,
    *,
    connect: bool = False,
    readonly: bool = False,
) -> dict:
    if alias:
        accounts = [resolve_account(config, alias)]
    else:
        accounts = list(config.accounts.values())
    reports = [await check_account(account, connect=connect) for account in accounts]
    if not reports:
        note("no Telegram account is set up yet; run: tg setup")
    for report in reports:
        if not report["checks"]["session_file"]:
            note(
                f"account {report['alias']!r} is not logged in; "
                f"run: tg setup {report['alias']}"
            )
    return {
        "runtime": _runtime_fingerprint(),
        "accounts": reports,
        "ok": all(report["ok"] for report in reports),
    }
