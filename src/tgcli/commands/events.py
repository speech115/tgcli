"""CLI handlers for `tg events` (tail, webhook dispatcher, DLQ, Claude channel)."""

from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time
from typing import Any

from tgcli import events as events_mod, output
from tgcli.errors import ConfigError


def _build_filter(args: Any) -> events_mod.EventFilter:
    accounts = frozenset(getattr(args, "accounts", None) or ())
    if getattr(args, "account", None):
        accounts = accounts | {str(args.account)}
    return events_mod.EventFilter(
        accounts=accounts,
        names=frozenset(getattr(args, "names", None) or ()),
        kinds=frozenset(getattr(args, "kinds", None) or ()),
        peers=frozenset(getattr(args, "peers", None) or ()),
        incoming_only=bool(getattr(args, "incoming_only", False)),
    )


def _read_env_secret(var_name: str | None) -> str | None:
    if not var_name:
        return None
    value = os.environ.get(var_name)
    if not value:
        raise ConfigError(f"environment variable {var_name!r} is unset or empty")
    return value


def tail(args: Any) -> dict[str, Any]:
    store = events_mod.EventStore()
    filt = _build_filter(args)
    since = int(getattr(args, "since", 0) or 0)
    limit = int(getattr(args, "limit", 50) or 50)
    if not getattr(args, "follow", False):
        items, gap_oldest = store.read_since(since, limit=limit, filt=filt)
        return {
            "events": items,
            "latest_seq": store.latest_seq(),
            "gap_oldest_seq": gap_oldest,
        }
    _stream_socket(
        since_seq=since if since > 0 else store.latest_seq(),
        filt=filt,
        on_frame=output.emit_json,
    )
    return {}


def _stream_socket(
    *,
    since_seq: int,
    filt: events_mod.EventFilter,
    on_frame,
    stop_event: threading.Event | None = None,
) -> None:
    sock_path = events_mod.events_socket_path()
    handshake = {
        "since_seq": since_seq,
        "accounts": sorted(filt.accounts),
        "names": sorted(filt.names),
        "kinds": sorted(filt.kinds),
        "peers": sorted(filt.peers),
        "incoming_only": filt.incoming_only,
    }
    while stop_event is None or not stop_event.is_set():
        if not sock_path.exists():
            time.sleep(0.25)
            continue
        conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            conn.connect(str(sock_path))
            conn.sendall(json.dumps(handshake).encode("utf-8") + b"\n")
            conn.settimeout(1.0)
            buf = b""
            while stop_event is None or not stop_event.is_set():
                try:
                    chunk = conn.recv(65536)
                except TimeoutError:
                    continue
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if not line.strip():
                        continue
                    frame = json.loads(line.decode("utf-8"))
                    if isinstance(frame, dict) and isinstance(frame.get("seq"), int):
                        handshake["since_seq"] = max(
                            int(handshake["since_seq"]), int(frame["seq"])
                        )
                    on_frame(frame)
        except (OSError, ValueError):
            time.sleep(0.25)
        finally:
            conn.close()


def webhook(args: Any) -> dict[str, Any]:
    store = events_mod.EventStore()
    filt = _build_filter(args)
    url = events_mod.validate_webhook_url(args.url)
    consumer = str(getattr(args, "consumer", None) or f"webhook:{url}")
    bearer = _read_env_secret(getattr(args, "token_env", None))
    secret = _read_env_secret(getattr(args, "secret_env", None))
    max_retries = int(getattr(args, "max_retries", 3) or 3)
    once = bool(getattr(args, "once", False))
    summary = events_mod.dispatch_pending(
        store,
        consumer=consumer,
        url=url,
        filt=filt,
        bearer_token=bearer,
        signing_secret=secret,
        max_retries=max_retries,
    )
    if once:
        return summary
    while True:
        time.sleep(0.5)
        events_mod.dispatch_pending(
            store,
            consumer=consumer,
            url=url,
            filt=filt,
            bearer_token=bearer,
            signing_secret=secret,
            max_retries=max_retries,
        )


def dlq(args: Any) -> dict[str, Any]:
    store = events_mod.EventStore()
    consumer = getattr(args, "consumer", None)
    entries = store.list_dead_letters(consumer=consumer)
    if not getattr(args, "replay", False):
        return {"dead_letters": entries, "count": len(entries)}
    bearer = _read_env_secret(getattr(args, "token_env", None))
    secret = _read_env_secret(getattr(args, "secret_env", None))
    replayed = 0
    failed = 0
    for item in entries:
        try:
            events_mod.deliver_webhook(
                item["target"],
                item["event"],
                bearer_token=bearer,
                signing_secret=secret,
            )
            store.delete_dead_letter(item["id"])
            replayed += 1
        except Exception:
            failed += 1
    return {"replayed": replayed, "failed": failed, "remaining": failed}


def channel_notification(event: dict[str, Any]) -> dict[str, Any]:
    """Format one Telegram event as a Claude Code Channels JSON-RPC notification."""
    msg = (event.get("data") or {}).get("message") or {}
    text = msg.get("text") or ""
    meta = {
        "event_id": str(event.get("event_id") or ""),
        "event": str(event.get("name") or ""),
        "account": str(event.get("account") or ""),
        "peer_id": str(event.get("peer_id") or ""),
        "chat_kind": str(event.get("chat_kind") or ""),
        "message_id": str(msg.get("id") or ""),
    }
    return {
        "jsonrpc": "2.0",
        "method": "notifications/claude/channel",
        "params": {
            "content": text or json.dumps(event.get("data") or {}, ensure_ascii=False),
            "meta": meta,
        },
    }


def handle_channel_rpc(request: dict[str, Any]) -> dict[str, Any] | None:
    """Handle one JSON-RPC request for the stdio Claude Code Channels MCP server."""
    method = request.get("method")
    req_id = request.get("id")
    if method == "initialize":
        params = request.get("params")
        requested_version = (
            params.get("protocolVersion")
            if isinstance(params, dict)
            and isinstance(params.get("protocolVersion"), str)
            else None
        )
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": requested_version or "2025-11-25",
                "capabilities": {"experimental": {"claude/channel": {}}},
                "serverInfo": {"name": "tgcli-channel", "version": "1.0.0"},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": []}}
    if req_id is None:
        return None
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"method not found: {method}"},
    }


def channel(args: Any) -> dict[str, Any]:
    """Run a stdio MCP server forwarding Telegram events to Claude Code Channels."""
    filt = _build_filter(args)
    store = events_mod.EventStore()
    stop = threading.Event()
    write_lock = threading.Lock()

    def emit(payload: dict[str, Any]) -> None:
        with write_lock:
            output.emit_json(payload)

    def forward(frame: dict[str, Any]) -> None:
        if "event_id" in frame and "name" in frame:
            emit(channel_notification(frame))

    pump: threading.Thread | None = None
    try:
        for line in sys.stdin:
            if not line.strip():
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(req, dict):
                continue
            reply = handle_channel_rpc(req)
            if reply is not None:
                emit(reply)
            if req.get("method") == "initialize" and pump is None:
                pump = threading.Thread(
                    target=_stream_socket,
                    kwargs={
                        "since_seq": store.latest_seq(),
                        "filt": filt,
                        "on_frame": forward,
                        "stop_event": stop,
                    },
                    name="tg-channel-pump",
                    daemon=True,
                )
                pump.start()
    finally:
        stop.set()
        if pump is not None:
            pump.join(timeout=2)
    return {}
