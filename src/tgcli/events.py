"""Real-time Telegram event log, local Unix socket fan-out, and webhook delivery.

Incoming MTProto updates already received by `tg-serve --daemon` / `--listen`
are normalized once, filtered through the Dictator-grade safety blacklist
(`777000` service codes and `[safety].deny_chats`), appended to a bounded
SQLite WAL ring buffer (`events.db`), and fanned out non-blockingly over
`keep/events.sock` (mode `0600`).

External consumers (OpenAI Dots via MCP Events / SEP-3415, Grokbot Routines,
OpenClaw, Hermes, Claude Code Channels) subscribe to the socket or poll
`events.db` with delivery-before-cursor-advance, Standard Webhooks HMAC-SHA256
signing, Bearer auth, and a dead-letter queue.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import json
import os
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from telethon import utils as telethon_utils
from telethon.tl import types

from tgcli import safety
from tgcli.errors import ConfigError, PolicyError
from tgcli.messages import message_to_dict
from tgcli.state_paths import (
    create_private,
    ensure_state_dir,
    restrict_file,
    state_dir,
)

MAX_STORED_EVENTS = 50_000
SUBSCRIBER_QUEUE_MAX = 256
DEFAULT_WEBHOOK_TIMEOUT = 10.0

EVENT_NAMES = (
    "telegram.message_new",
    "telegram.message_edit",
    "telegram.message_delete",
    "telegram.read_inbox",
    "telegram.reactions",
    "telegram.pinned",
)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    ts TEXT NOT NULL,
    account TEXT NOT NULL,
    peer_id INTEGER,
    chat_kind TEXT NOT NULL,
    pts INTEGER,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_account_seq ON events(account, seq);
CREATE INDEX IF NOT EXISTS idx_events_name_seq ON events(name, seq);
CREATE TABLE IF NOT EXISTS delivery_cursors (
    consumer TEXT PRIMARY KEY,
    last_seq INTEGER NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS dead_letters (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    consumer TEXT NOT NULL,
    seq INTEGER NOT NULL,
    event_id TEXT NOT NULL,
    target TEXT NOT NULL,
    payload TEXT NOT NULL,
    error TEXT NOT NULL,
    attempts INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    last_attempt_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_dead_letters_consumer ON dead_letters(consumer, id);
"""


def events_db_path() -> Path:
    return state_dir() / "events.db"


def events_socket_path() -> Path:
    return state_dir() / "keep" / "events.sock"


def chat_kind_for_peer(peer_id: int | None) -> str:
    if peer_id is None:
        return "unknown"
    if peer_id > 0:
        return "user"
    if peer_id <= -1_000_000_000_000:
        return "channel"
    return "group"


def _short_to_message(
    update: types.UpdateShortMessage | types.UpdateShortChatMessage,
) -> types.Message:
    if isinstance(update, types.UpdateShortMessage):
        peer: Any = types.PeerUser(update.user_id)
        from_id: Any = None if update.out else types.PeerUser(update.user_id)
    else:
        peer = types.PeerChat(update.chat_id)
        from_id = types.PeerUser(update.from_id)
    return types.Message(
        id=update.id,
        peer_id=peer,
        from_id=from_id,
        date=update.date,
        message=update.message,
        out=bool(update.out),
        mentioned=bool(update.mentioned),
        media_unread=bool(update.media_unread),
        silent=bool(update.silent),
        fwd_from=update.fwd_from,
        via_bot_id=update.via_bot_id,
        reply_to=update.reply_to,
        entities=update.entities,
        ttl_period=update.ttl_period,
    )


def normalize_update(
    account: str,
    update: object,
    *,
    deny_chats: frozenset[int] | None = None,
) -> dict[str, Any] | None:
    """Turn one raw Telethon update into a normalized event dict, or None.

    Service notifications (`777000`) and any chat in `[safety].deny_chats` are
    dropped unconditionally before persistence or fan-out.
    """
    now = datetime.now(UTC).isoformat()
    name: str | None = None
    peer_id: int | None = None
    pts: int | None = None
    data: dict[str, Any] = {}

    if isinstance(update, (types.UpdateNewMessage, types.UpdateNewChannelMessage)):
        msg = update.message
        if isinstance(msg, types.MessageEmpty) or not hasattr(msg, "date"):
            return None
        peer = getattr(msg, "peer_id", None)
        peer_id = int(telethon_utils.get_peer_id(peer)) if peer is not None else None
        name = "telegram.message_new"
        pts = getattr(update, "pts", None)
        data = {"message": message_to_dict(msg, None)}
    elif isinstance(update, (types.UpdateShortMessage, types.UpdateShortChatMessage)):
        msg = _short_to_message(update)
        peer = getattr(msg, "peer_id", None)
        peer_id = int(telethon_utils.get_peer_id(peer)) if peer is not None else None
        name = "telegram.message_new"
        pts = getattr(update, "pts", None)
        data = {"message": message_to_dict(msg, None)}
    elif isinstance(update, (types.UpdateEditMessage, types.UpdateEditChannelMessage)):
        msg = update.message
        if isinstance(msg, types.MessageEmpty) or not hasattr(msg, "date"):
            return None
        peer = getattr(msg, "peer_id", None)
        peer_id = int(telethon_utils.get_peer_id(peer)) if peer is not None else None
        name = "telegram.message_edit"
        pts = getattr(update, "pts", None)
        data = {"message": message_to_dict(msg, None)}
    elif isinstance(update, types.UpdateDeleteChannelMessages):
        peer_id = int(telethon_utils.get_peer_id(types.PeerChannel(update.channel_id)))
        name = "telegram.message_delete"
        pts = getattr(update, "pts", None)
        data = {"ids": list(update.messages)}
    elif isinstance(update, types.UpdateDeleteMessages):
        peer_id = None
        name = "telegram.message_delete"
        pts = getattr(update, "pts", None)
        data = {"ids": list(update.messages)}
    elif isinstance(update, types.UpdateReadHistoryInbox):
        peer_id = int(telethon_utils.get_peer_id(update.peer))
        name = "telegram.read_inbox"
        pts = getattr(update, "pts", None)
        data = {
            "max_id": int(update.max_id),
            "still_unread_count": int(update.still_unread_count),
        }
    elif isinstance(update, types.UpdateReadChannelInbox):
        peer_id = int(telethon_utils.get_peer_id(types.PeerChannel(update.channel_id)))
        name = "telegram.read_inbox"
        pts = getattr(update, "pts", None)
        data = {
            "max_id": int(update.max_id),
            "still_unread_count": int(update.still_unread_count),
        }
    elif isinstance(update, types.UpdateMessageReactions):
        peer_id = int(telethon_utils.get_peer_id(update.peer))
        name = "telegram.reactions"
        results = getattr(getattr(update, "reactions", None), "results", None) or ()
        counts = []
        for item in results:
            reaction = getattr(item, "reaction", None)
            emoji = getattr(reaction, "emoticon", None) or getattr(
                reaction, "document_id", None
            )
            counts.append({"reaction": emoji, "count": int(getattr(item, "count", 0))})
        data = {"message_id": int(update.msg_id), "counts": counts}
    elif isinstance(update, types.UpdatePinnedMessages):
        peer_id = int(telethon_utils.get_peer_id(update.peer))
        name = "telegram.pinned"
        pts = getattr(update, "pts", None)
        data = {"pinned": bool(update.pinned), "ids": list(update.messages)}
    elif isinstance(update, types.UpdatePinnedChannelMessages):
        peer_id = int(telethon_utils.get_peer_id(types.PeerChannel(update.channel_id)))
        name = "telegram.pinned"
        pts = getattr(update, "pts", None)
        data = {"pinned": bool(update.pinned), "ids": list(update.messages)}
    else:
        return None

    if safety.is_peer_denied(peer_id, deny_chats=deny_chats):
        return None

    return {
        "name": name,
        "ts": now,
        "account": account,
        "peer_id": peer_id,
        "chat_kind": chat_kind_for_peer(peer_id),
        "pts": int(pts) if isinstance(pts, int) and not isinstance(pts, bool) else None,
        "data": data,
    }


@dataclass(frozen=True)
class EventFilter:
    accounts: frozenset[str] = frozenset()
    names: frozenset[str] = frozenset()
    kinds: frozenset[str] = frozenset()
    peers: frozenset[int] = frozenset()
    incoming_only: bool = False

    def matches(self, event: dict[str, Any]) -> bool:
        if self.accounts and event.get("account") not in self.accounts:
            return False
        if self.names and event.get("name") not in self.names:
            return False
        if self.kinds and event.get("chat_kind") not in self.kinds:
            return False
        if self.peers and event.get("peer_id") not in self.peers:
            return False
        if self.incoming_only:
            msg = (event.get("data") or {}).get("message")
            if isinstance(msg, dict) and msg.get("out"):
                return False
        return True

    @classmethod
    def from_dict(cls, raw: object) -> EventFilter:
        if not isinstance(raw, dict):
            return cls()
        accounts = frozenset(
            str(x) for x in (raw.get("accounts") or ()) if isinstance(x, str)
        )
        names = frozenset(
            str(x) for x in (raw.get("names") or ()) if isinstance(x, str)
        )
        kinds = frozenset(
            str(x) for x in (raw.get("kinds") or ()) if isinstance(x, str)
        )
        peers = frozenset(
            int(x)
            for x in (raw.get("peers") or ())
            if isinstance(x, int) and not isinstance(x, bool)
        )
        return cls(
            accounts=accounts,
            names=names,
            kinds=kinds,
            peers=peers,
            incoming_only=bool(raw.get("incoming_only", False)),
        )


def _connect(path: Path) -> sqlite3.Connection:
    ensure_state_dir()
    if not path.exists():
        create_private(path)
    conn = sqlite3.connect(path, timeout=5.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(_SCHEMA_SQL)
    restrict_file(path)
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{path}{suffix}")
        if sidecar.exists():
            restrict_file(sidecar)
    return conn


class EventStore:
    """Bounded SQLite WAL event ring buffer with consumer cursors and DLQ."""

    def __init__(
        self, path: Path | None = None, *, max_events: int = MAX_STORED_EVENTS
    ) -> None:
        self.path = path if path is not None else events_db_path()
        self.max_events = max_events
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None

    def _get_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self._conn = _connect(self.path)
        return self._conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def append(self, event: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            conn = self._get_conn()
            try:
                conn.execute("BEGIN IMMEDIATE")
                placeholder_id = f"pending_{time.time_ns()}"
                cur = conn.execute(
                    "INSERT INTO events("
                    "event_id, name, ts, account, peer_id, chat_kind, pts, payload"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        placeholder_id,
                        event["name"],
                        event["ts"],
                        event["account"],
                        event.get("peer_id"),
                        event["chat_kind"],
                        event.get("pts"),
                        "{}",
                    ),
                )
                seq = int(cur.lastrowid or 0)
                event_id = f"evt_{event['account']}_{seq}"
                full = {
                    "seq": seq,
                    "event_id": event_id,
                    **event,
                }
                conn.execute(
                    "UPDATE events SET event_id = ?, payload = ? WHERE seq = ?",
                    (event_id, json.dumps(full, ensure_ascii=False, default=str), seq),
                )
                if seq > self.max_events:
                    conn.execute(
                        "DELETE FROM events WHERE seq <= ?", (seq - self.max_events,)
                    )
                conn.commit()
                return full
            except Exception:
                if conn.in_transaction:
                    conn.rollback()
                raise

    def latest_seq(self) -> int:
        if not self.path.is_file():
            return 0
        conn = _connect(self.path)
        try:
            row = conn.execute("SELECT MAX(seq) FROM events").fetchone()
            return int(row[0]) if row and row[0] is not None else 0
        finally:
            conn.close()

    def read_since(
        self,
        since_seq: int = 0,
        *,
        limit: int = 100,
        filt: EventFilter | None = None,
    ) -> tuple[list[dict[str, Any]], int | None]:
        if not self.path.is_file():
            return [], None
        conn = _connect(self.path)
        try:
            bounds = conn.execute("SELECT MIN(seq) FROM events").fetchone()
            oldest = int(bounds[0]) if bounds and bounds[0] is not None else None
            gap_oldest: int | None = None
            if since_seq > 0 and oldest is not None and since_seq < oldest - 1:
                gap_oldest = oldest
            rows = conn.execute(
                "SELECT payload FROM events WHERE seq > ? ORDER BY seq ASC",
                (since_seq,),
            )
            matched: list[dict[str, Any]] = []
            for row in rows:
                item = json.loads(row["payload"])
                if filt is None or filt.matches(item):
                    matched.append(item)
                    if len(matched) >= limit:
                        break
            return matched, gap_oldest
        finally:
            conn.close()

    def get_cursor(self, consumer: str) -> int:
        if not self.path.is_file():
            return 0
        conn = _connect(self.path)
        try:
            row = conn.execute(
                "SELECT last_seq FROM delivery_cursors WHERE consumer = ?",
                (consumer,),
            ).fetchone()
            return int(row["last_seq"]) if row is not None else 0
        finally:
            conn.close()

    def advance_cursor(self, consumer: str, seq: int) -> None:
        conn = _connect(self.path)
        try:
            with conn:
                conn.execute(
                    "INSERT INTO delivery_cursors(consumer, last_seq, updated_at) "
                    "VALUES (?, ?, ?) "
                    "ON CONFLICT(consumer) DO UPDATE SET "
                    "last_seq = MAX(delivery_cursors.last_seq, excluded.last_seq), "
                    "updated_at = excluded.updated_at",
                    (consumer, int(seq), datetime.now(UTC).isoformat()),
                )
        finally:
            conn.close()

    def record_dead_letter(
        self,
        consumer: str,
        event: dict[str, Any],
        target: str,
        error: str,
        attempts: int,
    ) -> int:
        now = datetime.now(UTC).isoformat()
        conn = _connect(self.path)
        try:
            with conn:
                cur = conn.execute(
                    "INSERT INTO dead_letters("
                    "consumer, seq, event_id, target, payload, error, attempts, "
                    "created_at, last_attempt_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        consumer,
                        int(event["seq"]),
                        str(event["event_id"]),
                        target,
                        json.dumps(event, ensure_ascii=False, default=str),
                        error,
                        int(attempts),
                        now,
                        now,
                    ),
                )
                return int(cur.lastrowid or 0)
        finally:
            conn.close()

    def list_dead_letters(
        self, consumer: str | None = None, *, limit: int = 100
    ) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        conn = _connect(self.path)
        try:
            if consumer is not None:
                rows = conn.execute(
                    "SELECT * FROM dead_letters WHERE consumer = ? "
                    "ORDER BY id ASC LIMIT ?",
                    (consumer, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM dead_letters ORDER BY id ASC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [
                {
                    "id": int(row["id"]),
                    "consumer": str(row["consumer"]),
                    "seq": int(row["seq"]),
                    "event_id": str(row["event_id"]),
                    "target": str(row["target"]),
                    "event": json.loads(row["payload"]),
                    "error": str(row["error"]),
                    "attempts": int(row["attempts"]),
                    "created_at": str(row["created_at"]),
                    "last_attempt_at": str(row["last_attempt_at"]),
                }
                for row in rows
            ]
        finally:
            conn.close()

    def delete_dead_letter(self, row_id: int) -> None:
        if not self.path.is_file():
            return
        conn = _connect(self.path)
        try:
            with conn:
                conn.execute("DELETE FROM dead_letters WHERE id = ?", (row_id,))
        finally:
            conn.close()


class _Subscriber:
    def __init__(self, filt: EventFilter, maxsize: int = SUBSCRIBER_QUEUE_MAX) -> None:
        self.filt = filt
        self.queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=maxsize)
        self.dropped = 0

    def offer(self, event: dict[str, Any]) -> None:
        if not self.filt.matches(event):
            return
        if self.queue.full():
            with contextlib.suppress(asyncio.QueueEmpty):
                self.queue.get_nowait()
            self.dropped += 1
        with contextlib.suppress(asyncio.QueueFull):
            self.queue.put_nowait(event)


class EventBus:
    """In-process non-blocking pub/sub with an asyncio Unix socket server."""

    def __init__(self, store: EventStore | None = None) -> None:
        self.store = store if store is not None else EventStore()
        self._subscribers: set[_Subscriber] = set()
        self._client_tasks: set[asyncio.Task[None]] = set()
        self._server: asyncio.Server | None = None
        self._sock_path: Path | None = None

    def publish(self, event: dict[str, Any]) -> None:
        for sub in list(self._subscribers):
            sub.offer(event)

    async def start_unix(self, path: Path | None = None) -> Path:
        ensure_state_dir("keep")
        sock_path = path if path is not None else events_socket_path()
        sock_path.unlink(missing_ok=True)
        self._sock_path = sock_path
        self._server = await asyncio.start_unix_server(
            self._handle_client, path=str(sock_path)
        )
        os.chmod(sock_path, 0o600)
        return sock_path

    async def close(self) -> None:
        server, self._server = self._server, None
        for task in list(self._client_tasks):
            task.cancel()
        if self._client_tasks:
            await asyncio.gather(*list(self._client_tasks), return_exceptions=True)
        if server is not None:
            server.close()
            await server.wait_closed()
        if self._sock_path is not None:
            self._sock_path.unlink(missing_ok=True)
            self._sock_path = None
        self.store.close()

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        current = asyncio.current_task()
        if current is not None:
            self._client_tasks.add(current)
        sub: _Subscriber | None = None
        eof_task: asyncio.Task[bytes] | None = None
        try:
            raw = await asyncio.wait_for(reader.readline(), timeout=5.0)
            if not raw:
                return
            try:
                handshake = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                return
            filt = EventFilter.from_dict(handshake)
            since_seq = (
                int(handshake.get("since_seq", 0))
                if isinstance(handshake, dict)
                and isinstance(handshake.get("since_seq", 0), int)
                else 0
            )
            sub = _Subscriber(filt)
            self._subscribers.add(sub)
            last_sent = since_seq
            if since_seq >= 0:
                backlog, gap_oldest = await asyncio.to_thread(
                    self.store.read_since, since_seq, limit=1000, filt=filt
                )
                if gap_oldest is not None:
                    await _write_ndjson(
                        writer, {"type": "gap", "oldest_seq": gap_oldest}
                    )
                for item in backlog:
                    await _write_ndjson(writer, item)
                    last_sent = max(last_sent, int(item["seq"]))
            eof_task = asyncio.create_task(reader.read(1))
            while True:
                get_task = asyncio.create_task(sub.queue.get())
                done, _ = await asyncio.wait(
                    {get_task, eof_task}, return_when=asyncio.FIRST_COMPLETED
                )
                if eof_task in done:
                    get_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await get_task
                    break
                event = get_task.result()
                if sub.dropped:
                    dropped, sub.dropped = sub.dropped, 0
                    await _write_ndjson(writer, {"type": "lag", "dropped": dropped})
                seq = int(event["seq"])
                if seq <= last_sent:
                    continue
                await _write_ndjson(writer, event)
                last_sent = seq
        except (OSError, TimeoutError, asyncio.CancelledError):
            pass
        finally:
            if eof_task is not None and not eof_task.done():
                eof_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await eof_task
            if sub is not None:
                self._subscribers.discard(sub)
            if current is not None:
                self._client_tasks.discard(current)
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()


async def _write_ndjson(writer: asyncio.StreamWriter, payload: dict[str, Any]) -> None:
    line = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8") + b"\n"
    writer.write(line)
    await writer.drain()


def sign_standard_webhook(
    secret: str, event_id: str, timestamp: int, body: bytes
) -> dict[str, str]:
    """Standard Webhooks / SEP-3415 HMAC-SHA256 headers (`whsec_` supported)."""
    raw_secret = secret.removeprefix("whsec_")
    try:
        key = base64.b64decode(raw_secret, validate=True)
    except (ValueError, TypeError):
        key = secret.encode("utf-8")
    signed_payload = f"{event_id}.{timestamp}.".encode() + body
    digest = hmac.new(key, signed_payload, hashlib.sha256).digest()
    signature = f"v1,{base64.b64encode(digest).decode('ascii')}"
    return {
        "webhook-id": event_id,
        "webhook-timestamp": str(timestamp),
        "webhook-signature": signature,
    }


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise PolicyError(f"webhook redirect blocked (HTTP {code})")


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def validate_webhook_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ConfigError(f"invalid webhook url {url!r}; expected http(s)://host/...")
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "http" and host not in _LOOPBACK_HOSTS:
        raise ConfigError(
            f"cleartext http webhook url {url!r} is only allowed for loopback hosts; "
            "use https://"
        )
    return url


def deliver_webhook(
    url: str,
    event: dict[str, Any],
    *,
    bearer_token: str | None = None,
    signing_secret: str | None = None,
    timeout: float = DEFAULT_WEBHOOK_TIMEOUT,
) -> int:
    """POST one event JSON payload; returns HTTP status code or raises on error."""
    validate_webhook_url(url)
    body = json.dumps(event, ensure_ascii=False, default=str).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "tgcli-events/1",
    }
    if bearer_token:
        headers["Authorization"] = f"Bearer {bearer_token}"
    if signing_secret:
        headers.update(
            sign_standard_webhook(
                signing_secret,
                str(event["event_id"]),
                int(time.time()),
                body,
            )
        )
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with _NO_REDIRECT_OPENER.open(req, timeout=timeout) as resp:
            status = int(resp.status)
            if 200 <= status < 300:
                return status
            raise PolicyError(f"webhook returned HTTP {status}")
    except PolicyError:
        raise
    except urllib.error.HTTPError as exc:
        raise PolicyError(f"webhook returned HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise PolicyError(f"webhook network error: {exc.reason}") from exc


def dispatch_pending(
    store: EventStore,
    *,
    consumer: str,
    url: str,
    filt: EventFilter | None = None,
    bearer_token: str | None = None,
    signing_secret: str | None = None,
    max_retries: int = 3,
    retry_delay: float = 0.5,
    timeout: float = DEFAULT_WEBHOOK_TIMEOUT,
    limit: int = 100,
    deliver=deliver_webhook,
) -> dict[str, Any]:
    """Deliver pending events with delivery-before-cursor-advance and DLQ fallback."""
    validate_webhook_url(url)
    cursor = store.get_cursor(consumer)
    latest = store.latest_seq()
    items, gap_oldest = store.read_since(cursor, limit=limit, filt=filt)
    delivered = 0
    dead_lettered = 0
    if not items and latest > cursor:
        store.advance_cursor(consumer, latest)
    for event in items:
        seq = int(event["seq"])
        last_error = ""
        ok = False
        attempts = 0
        for attempt in range(1, max(max_retries, 1) + 1):
            attempts = attempt
            try:
                deliver(
                    url,
                    event,
                    bearer_token=bearer_token,
                    signing_secret=signing_secret,
                    timeout=timeout,
                )
                ok = True
                break
            except Exception as exc:
                last_error = str(exc)
                if attempt < max_retries and retry_delay > 0:
                    time.sleep(retry_delay * attempt)
        if ok:
            store.advance_cursor(consumer, seq)
            delivered += 1
        else:
            store.record_dead_letter(consumer, event, url, last_error, attempts)
            store.advance_cursor(consumer, seq)
            dead_lettered += 1
    return {
        "consumer": consumer,
        "cursor_before": cursor,
        "cursor_after": store.get_cursor(consumer),
        "delivered": delivered,
        "dead_lettered": dead_lettered,
        "gap_oldest_seq": gap_oldest,
    }
