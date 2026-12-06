"""`tg archive` surface."""

from __future__ import annotations

import fcntl
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from tgcli.archive import limits, store as store_mod
from tgcli.config import Config, load_config, resolve_account
from tgcli.errors import ConfigError, NotFoundError, PolicyError
from tgcli.state_paths import private_dir

TAKEOUT_MESSAGE_KWARGS = {"chats": True, "megagroups": True, "channels": True}


def message_takeout(tg):
    takeout_id = tg.session.takeout_id
    if type(takeout_id) is int:
        return tg.takeout()
    if takeout_id is not None:
        tg.session.takeout_id = None
    return tg.takeout(**TAKEOUT_MESSAGE_KWARGS)


def archive_root(config: Config | None = None) -> Path:
    cfg = config if config is not None else load_config()
    if cfg.archive_root is not None:
        return private_dir(cfg.archive_root)
    return store_mod.default_archive_root()


def account_dir(alias: str, config: Config | None = None) -> Path:
    return store_mod.ensure_account_dir(archive_root(config), alias)


def db_path(alias: str, config: Config | None = None) -> Path:
    return store_mod.db_path_for(account_dir(alias, config))


@contextmanager
def _one_run_per_account(directory: Path, name: str, command: str) -> Generator[None]:
    """Refuse a second run: two transcribes would repeat the same rows, and
    two syncs would each write back the update cursor they read at start."""
    with (directory / f"{name}.lock").open("w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ConfigError(
                f"{command} is already running for this account; retry when it finishes"
            ) from None
        yield


def _open_existing(alias: str, config: Config | None = None, *, verify: bool = True):
    path = db_path(alias, config)
    if not path.exists():
        raise NotFoundError("archive store is not initialized; run: tg archive init")
    return store_mod.connect(path, verify=verify)


def offline_read(alias: str, operation, *args, config: Config | None = None, **kwargs):
    with store_mod.reading(db_path(alias, config)):
        conn = _open_existing(alias, config, verify=False)
        try:
            store_mod.require_bound_alias(conn, alias)
            data = operation(conn, *args, **kwargs)
        finally:
            conn.close()
    data["account"] = {"alias": alias}
    return data


async def init_archive(tg, alias: str, config: Config | None = None) -> dict:
    me = await tg.get_me()
    if me is None or getattr(me, "id", None) is None:
        raise PolicyError("archive init requires an authorized session")
    directory = account_dir(alias, config)
    path = store_mod.db_path_for(directory)
    conn = store_mod.connect(path)
    try:
        created = store_mod.ensure_meta(
            conn, account_user_id=int(me.id), account_alias=alias
        )
        meta = store_mod.read_meta(conn)
    finally:
        conn.close()
    return {
        "created": created,
        "path": str(path),
        "account": {"alias": meta["account_alias"], "user_id": meta["account_user_id"]},
        "schema_version": store_mod.SCHEMA_VERSION,
    }


async def add_chat(tg, alias: str, chat: str, config: Config | None = None) -> dict:
    from tgcli.archive import backfill as backfill_mod, scope as scope_mod

    me = await tg.get_me()
    conn = _open_existing(alias, config)
    try:
        store_mod.require_bound_user(conn, int(me.id), alias)
        entity = await backfill_mod.resolve_entity(tg, chat)
        kind = scope_mod.classify_entity(entity)
        scope_mod.require_explicit_kind(kind)
        entry = store_mod.add_scope(
            conn,
            peer_id=scope_mod.peer_id(entity),
            kind=kind,
            title=scope_mod.entity_title(entity),
            username=getattr(entity, "username", None),
            chat_ref=chat,
        )
    finally:
        conn.close()
    return {"added": entry}


async def remove_chat(tg, alias: str, chat: str, config: Config | None = None) -> dict:
    from tgcli.archive import backfill as backfill_mod, scope as scope_mod

    me = await tg.get_me()
    conn = _open_existing(alias, config)
    try:
        store_mod.require_bound_user(conn, int(me.id), alias)
        entity = await backfill_mod.resolve_entity(tg, chat)
        peer = scope_mod.peer_id(entity)
        removed = store_mod.remove_scope(conn, peer)
        if removed is None:
            raise NotFoundError(f"chat not in archive scope: {chat!r}")
    finally:
        conn.close()
    return {"removed": removed}


def list_scope(alias: str, config: Config | None = None) -> dict:
    with store_mod.reading(db_path(alias, config)):
        conn = _open_existing(alias, config, verify=False)
        try:
            store_mod.require_bound_alias(conn, alias)
            explicit = store_mod.list_scope(conn)
        finally:
            conn.close()
    return {
        "account": {"alias": alias},
        "standing": {
            "kind": "private",
            "description": "private 1:1 dialogs",
        },
        "explicit": explicit,
    }


def status(alias: str, config: Config | None = None) -> dict:
    with store_mod.reading(db_path(alias, config)):
        conn = _open_existing(alias, config, verify=False)
        try:
            meta = store_mod.require_bound_alias(conn, alias)
            counts = store_mod.counts(conn)
            transcript_status = store_mod.transcript_status_counts(conn)
            transcript_errors = store_mod.transcript_errors(conn)
            dialogs = [
                {key: value for key, value in row.items() if key != "channel_pts"}
                for row in store_mod.list_sync_state(conn)
            ]
            account_sync = store_mod.read_account_sync(conn)
            last_errors = [
                {"peer_id": row["peer_id"], "error": row["last_error"]}
                for row in dialogs
                if row.get("last_error")
            ]
            version = store_mod.schema_version(conn)
        finally:
            conn.close()
    return {
        "account": {
            "alias": meta["account_alias"],
            "user_id": meta["account_user_id"],
        },
        "path": str(db_path(alias, config)),
        "schema_version": version,
        "counts": counts,
        "dialogs": dialogs,
        "transcript_queue": counts["transcript_queue"],
        "transcript_status": transcript_status,
        "transcript_errors": transcript_errors,
        "last_errors": last_errors,
        "gap": account_sync["gap"],
        "gaps": account_sync["gaps"],
        "last_sync_at": account_sync["last_sync_at"],
        "has_cursor": account_sync["changes_cursor"] is not None,
    }


async def backfill(
    tg,
    alias: str,
    chats: list[str],
    *,
    limit: int,
    private: bool = False,
    max_dialogs: int | None = None,
    takeout: bool = False,
    config: Config | None = None,
    should_stop=None,
) -> dict:
    """Arguments arrive normalized by `archive/preflight.py`."""
    from tgcli import pace
    from tgcli.archive import backfill as backfill_mod, sync as sync_mod

    me = await tg.get_me()
    path = db_path(alias, config)
    with store_mod.reading(path):
        conn = _open_existing(alias, config, verify=False)
        try:
            store_mod.require_bound_user(conn, int(me.id), alias)
            data: dict[str, Any]

            async def _run_history(history_tg, page_wait: float) -> dict[str, Any]:
                if private:
                    assert max_dialogs is not None
                    return await backfill_mod.backfill_private(
                        tg,
                        conn,
                        limit=limit,
                        max_dialogs=max_dialogs,
                        account_user_id=int(me.id),
                        history_tg=history_tg,
                        page_wait=page_wait,
                    )
                dialogs, stop_reason = await backfill_mod.backfill_dialogs(
                    tg,
                    conn,
                    chats,
                    limit=limit,
                    account_user_id=int(me.id),
                    history_tg=history_tg,
                    page_wait=page_wait,
                )
                result: dict[str, Any] = {
                    "mode": "chats",
                    "limit": limit,
                    "dialogs": dialogs,
                    "stored": sum(item["stored"] for item in dialogs),
                }
                if stop_reason is not None:
                    result["stop_reason"] = stop_reason
                    result["deferred"] = len(chats) - len(dialogs)
                    resume = chats[len(dialogs)] if len(dialogs) < len(chats) else None
                    result["resume"] = resume
                return result

            if takeout:
                async with message_takeout(tg) as history_client:
                    data = await _run_history(history_client, 0)
                data["takeout"] = True
            else:
                data = await _run_history(tg, pace.PAGE_WAIT_S)
            data["media"] = await sync_mod.fetch_media(
                tg,
                conn,
                account_alias=alias,
                account_user_id=int(me.id),
                account_dir=account_dir(alias, config),
                limit=limits.default("sync", "--max-media"),
                should_stop=should_stop,
            )
            data["remaining"] = bool(
                any(item["more"] for item in data["dialogs"])
                or data.get("deferred", 0)
                or data["media"]["remaining"]
            )
            data["account"] = {"alias": alias, "user_id": int(me.id)}
            return data
        finally:
            conn.close()


async def sync(
    tg,
    alias: str,
    *,
    max_events: int,
    max_dialogs: int,
    max_media: int,
    config: Config | None = None,
    should_stop=None,
) -> dict:
    """Budgets arrive normalized by `archive/preflight.py`."""
    from tgcli.archive import sync as sync_mod

    me = await tg.get_me()
    path = db_path(alias, config)
    with store_mod.reading(path):
        conn = _open_existing(alias, config, verify=False)
        try:
            store_mod.require_bound_user(conn, int(me.id), alias)
            directory = account_dir(alias, config)
            with _one_run_per_account(directory, "sync", "archive sync"):
                data = await sync_mod.sync_archive(
                    tg,
                    conn,
                    account_user_id=int(me.id),
                    max_events=max_events,
                    max_dialogs=max_dialogs,
                    max_media=max_media,
                    account_alias=alias,
                    account_dir=directory,
                    should_stop=should_stop,
                )
        finally:
            conn.close()
    data["account"] = {"alias": alias, "user_id": int(me.id)}
    data["max_events"] = max_events
    data["max_dialogs"] = max_dialogs
    data["max_media"] = max_media
    return data


def transcribe(
    alias: str,
    *,
    limit: int,
    max_attempts: int,
    config: Config | None = None,
    should_stop=None,
) -> dict:
    """Caps arrive normalized by `archive/preflight.py`."""
    from tgcli.archive import transcribe as transcribe_mod

    path = db_path(alias, config)
    with store_mod.reading(path):
        conn = _open_existing(alias, config, verify=False)
        try:
            store_mod.require_bound_alias(conn, alias)
            directory = account_dir(alias, config)
            with _one_run_per_account(directory, "transcribe", "archive transcribe"):
                data = transcribe_mod.run_queue(
                    conn,
                    directory,
                    limit=limit,
                    max_attempts=max_attempts,
                    should_stop=should_stop,
                )
        finally:
            conn.close()
    data["account"] = {"alias": alias}
    return data


def resolve_alias(account_flag: str | None, config: Config | None = None) -> str:
    cfg = config if config is not None else load_config()
    return resolve_account(cfg, account_flag).alias
