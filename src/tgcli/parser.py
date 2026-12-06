"""The tg argparse grammar: subparser tree only, no behaviour.

Kept apart from cli.py so the command surface can be read and changed without
touching process lifecycle, and from preflight.py so grammar-level shape checks
stay distinct from safety gates.
"""

from __future__ import annotations

import argparse
import functools

from tgcli import __version__
from tgcli.archive import arguments as archive_arguments
from tgcli.formatting import FORMATS, mask_phones_in_text
from tgcli.media_kinds import MEDIA_KINDS


class _Parser(argparse.ArgumentParser):
    """Every parser in the tree: flags must be spelled in full.

    argparse otherwise accepts any unique long-option prefix, so `--c` reaches
    `--confirm` and `--w` reaches `--write` — the gates that exist precisely
    because a mutation has to be typed deliberately. `add_subparsers` defaults
    `parser_class` to `type(self)`, so every subparser inherits this.

    Parse errors quote the caller's argv, and argparse writes them to stderr
    itself, past `output.emit_error`; they are masked here so a phone typed as
    an argument stays masked too (the CLI contract).
    """

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("allow_abbrev", False)
        super().__init__(*args, **kwargs)

    def error(self, message):
        super().error(mask_phones_in_text(message))


def _global_flags() -> _Parser:
    global_flags = _Parser(add_help=False, argument_default=argparse.SUPPRESS)
    global_flags.add_argument("--account", help="account alias from config")
    global_flags.add_argument(
        "--session-role",
        dest="session_role",
        metavar="NAME",
        help="named session role beside the primary",
    )
    global_flags.add_argument("--json", action="store_true", help="JSON to stdout")
    global_flags.add_argument("--readonly", action="store_true")
    global_flags.add_argument("--timeout", type=float)
    global_flags.add_argument(
        "--max-runtime",
        type=float,
        dest="max_runtime",
        metavar="SECONDS",
        help="wall-clock cap for long runs: exhausting it is a normal stop, "
        "exit 0 with a resume pointer",
    )
    global_flags.add_argument("-v", "--verbose", action="store_true")
    return global_flags


def build_parser() -> argparse.ArgumentParser:
    global_flags = _global_flags()
    parser = _Parser(
        prog="tg", description="Stateless Telegram CLI", parents=[global_flags]
    )
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_accounts = sub.add_parser(
        "accounts", help="Manage accounts", parents=[global_flags]
    )
    accounts_sub = p_accounts.add_subparsers(dest="subcommand", required=True)
    accounts_sub.add_parser(
        "list", help="List configured accounts", parents=[global_flags]
    )
    p_show = accounts_sub.add_parser(
        "show",
        help="Show offline account and session status",
        parents=[global_flags],
    )
    p_show.add_argument("alias", metavar="ALIAS")
    p_remove = accounts_sub.add_parser(
        "remove",
        help="Remove a configured account",
        parents=[global_flags],
    )
    p_remove.add_argument("alias", metavar="ALIAS")
    p_remove.add_argument(
        "--confirm",
        action="store_true",
        help="actually remove; without this, refuse",
    )
    p_remove.add_argument(
        "--keep-session",
        action="store_true",
        help="leave the session file and .bak in place",
    )
    p_remove.add_argument(
        "--role",
        dest="remove_role",
        metavar="NAME",
        help="remove one named session role without touching config or primary",
    )
    p_login = accounts_sub.add_parser(
        "login",
        help="Authorize a session by phone + confirmation code",
        parents=[global_flags],
    )
    p_login.add_argument("alias", nargs="?", metavar="ALIAS")
    p_login.add_argument(
        "--continue",
        dest="continue_id",
        metavar="LOGIN_ID",
        help="resume a pending login attempt",
    )
    p_login.add_argument("--phone", help="phone number for authorization")
    p_login.add_argument("--api-id", dest="api_id", type=int)
    p_login.add_argument("--api-hash", dest="api_hash")
    p_login.add_argument(
        "--force",
        action="store_true",
        help="replace a still-authorized session",
    )
    p_login.add_argument(
        "--code",
        help="confirmation code, or - to read one line from stdin",
    )
    p_login.add_argument(
        "--password-stdin",
        action="store_true",
        help="read the cloud password from stdin (never argv)",
    )
    p_login.add_argument(
        "--role",
        dest="login_role",
        metavar="NAME",
        help="authorize a named session role beside the primary",
    )

    p_setup = sub.add_parser(
        "setup",
        help="Log in to Telegram through a page in the browser",
        parents=[global_flags],
    )
    p_setup.add_argument(
        "alias",
        nargs="?",
        metavar="ALIAS",
        help="account alias (default: --account, the config default, or main)",
    )
    p_setup.add_argument(
        "--no-browser",
        dest="no_browser",
        action="store_true",
        help="print the page's link without opening a browser",
    )

    p_dialogs = sub.add_parser("dialogs", help="List dialogs", parents=[global_flags])
    p_dialogs.add_argument("--limit", type=int, default=50)
    p_dialogs.add_argument("--unread-only", action="store_true")
    p_dialogs.add_argument("--kind", choices=["user", "group", "channel"])
    p_dialogs.add_argument(
        "--live",
        action="store_true",
        help="bypass fresh local archive cache and fetch directly from Telegram",
    )

    sub.add_parser(
        "status",
        help="Offline overview of all accounts, daemons, archives, and clones",
        parents=[global_flags],
    )

    p_doctor = sub.add_parser(
        "doctor", help="Check environment and session health", parents=[global_flags]
    )
    p_doctor.add_argument(
        "--connect",
        action="store_true",
        help="also probe Telegram authorization (live)",
    )

    archive_arguments.add_to(sub, global_flags)

    p_read = sub.add_parser(
        "read", help="Read recent messages from a dialog", parents=[global_flags]
    )
    p_read.add_argument("chat", help="@username, t.me link, or dialog id")
    p_read.add_argument("--limit", type=int, default=20)
    p_read.add_argument(
        "--before-id", type=int, help="only messages older than this id"
    )
    p_read.add_argument("--after-id", type=int, help="only messages newer than this id")
    p_read.add_argument("--since", help="ISO date/datetime lower bound")
    p_read.add_argument("--until", help="ISO date/datetime upper bound")
    p_read.add_argument("--topic", type=int, help="forum topic id")
    p_read.add_argument(
        "--live",
        action="store_true",
        help="bypass fresh local archive and fetch directly from Telegram",
    )

    p_search = sub.add_parser(
        "search", help="Search messages in a dialog", parents=[global_flags]
    )
    p_search.add_argument("chat", nargs="?", help="@username, t.me link, or dialog id")
    p_search.add_argument("query", nargs="?")
    p_search.add_argument("--all", action="store_true")
    p_search.add_argument("--limit", type=int, default=20)
    p_search.add_argument("--from", dest="from_user")
    p_search.add_argument("--since", help="ISO date/datetime lower bound")
    p_search.add_argument(
        "--live",
        action="store_true",
        help="bypass fresh local archive and search directly in Telegram",
    )

    p_message = sub.add_parser(
        "message", help="Read one message by id", parents=[global_flags]
    )
    p_message.add_argument("chat", help="@username, t.me link, or dialog id")
    p_message.add_argument("message_id", type=int)
    p_message.add_argument("--context", type=int, default=0)

    p_info = sub.add_parser("info", help="Show dialog metadata", parents=[global_flags])
    p_info.add_argument("chat", help="@username, t.me link, or dialog id")
    p_info.add_argument("--full", action="store_true")

    p_resolve = sub.add_parser(
        "resolve",
        help="Resolve a phone, @username, link, or id to a peer",
        parents=[global_flags],
    )
    p_resolve.add_argument("ref", help="+phone, @username, t.me link, or dialog id")

    p_media = sub.add_parser(
        "media", help="Inspect or download message media", parents=[global_flags]
    )
    media_sub = p_media.add_subparsers(dest="media_command", required=True)
    p_download = media_sub.add_parser("download", parents=[global_flags])
    p_download.add_argument("source", help="t.me link or chat reference")
    p_download.add_argument("message_id", nargs="?", type=int)
    p_download.add_argument(
        "--output", help="final output path or bulk output directory"
    )
    p_download.add_argument(
        "--parallel",
        type=int,
        default=4,
        help="chunk requests in flight for one large file (default 4)",
    )
    p_download.add_argument(
        "--message-ids",
        dest="message_ids",
        help="comma-separated message ids for bulk download (max 100)",
    )
    p_download.add_argument(
        "--type",
        dest="media_type",
        choices=list(MEDIA_KINDS),
        help="bulk: keep only this media kind",
    )
    p_download.add_argument(
        "--since", help="bulk: ISO 8601 lower bound on message date"
    )
    p_download.add_argument(
        "--limit",
        type=int,
        dest="download_limit",
        help="bulk filter mode max items (default 100, max 100)",
    )
    p_download.add_argument(
        "--codec",
        choices=("h264", "h265", "hevc", "av1"),
        help="story video: pick this encoding from document/alt_documents",
    )
    p_download.add_argument(
        "--album",
        action="store_true",
        help="download every media message in the target message's album",
    )
    p_manifest = media_sub.add_parser(
        "manifest",
        help="List media in a chat without downloading",
        parents=[global_flags],
    )
    p_manifest.add_argument("source", help="@username, t.me link, or dialog id")
    p_manifest.add_argument(
        "--type",
        dest="media_type",
        choices=list(MEDIA_KINDS),
        help="keep only this media kind",
    )
    p_manifest.add_argument("--since", help="ISO 8601 lower bound on message date")
    p_manifest.add_argument("--limit", type=int, default=100)

    p_send = sub.add_parser(
        "send", help="Send a message or file", parents=[global_flags]
    )
    p_send.add_argument("chat", help="@username, t.me link, or dialog id")
    p_send.add_argument("text", nargs="?", help="message text")
    p_send.add_argument(
        "--format",
        choices=FORMATS,
        default=None,
        dest="format",
        help=(
            "rich-text format of TEXT/caption, default md "
            "(html supports quote/spoiler/custom emoji)"
        ),
    )
    p_send.add_argument("--reply-to", type=int, dest="reply_to")
    p_send.add_argument("--file")
    p_send.add_argument("--caption")
    p_send.add_argument("--topic", type=int)
    p_send.add_argument("--silent", action="store_true")

    p_edit = sub.add_parser("edit", help="Edit a message", parents=[global_flags])
    p_edit.add_argument("chat")
    p_edit.add_argument("message_id", type=int)
    p_edit.add_argument("text")
    p_edit.add_argument(
        "--format",
        choices=FORMATS,
        default=None,
        dest="format",
        help=(
            "rich-text format of TEXT, default plain "
            "(html supports quote/spoiler/custom emoji)"
        ),
    )

    p_delete = sub.add_parser("delete", help="Delete a message", parents=[global_flags])
    p_delete.add_argument("chat")
    p_delete.add_argument("message_id", type=int)

    p_forward = sub.add_parser(
        "forward",
        help="Forward a message to another chat",
        parents=[global_flags],
    )
    p_forward.add_argument("from_chat", help="source chat")
    p_forward.add_argument("message_id", type=int, help="id of the message to forward")
    p_forward.add_argument("chat", help="destination chat")
    p_forward.add_argument(
        "--copy",
        action="store_true",
        help='send as a new message, without the "Forwarded from" header',
    )
    p_forward.add_argument("--silent", action="store_true")

    p_clone = sub.add_parser(
        "clone", help="Copy a supported chat", parents=[global_flags]
    )
    clone_sub = p_clone.add_subparsers(dest="clone_command", required=True)
    p_clone_status = clone_sub.add_parser("status", parents=[global_flags])
    p_clone_status.add_argument(
        "source", nargs="?", help="filter to one source (id or title substring)"
    )
    p_clone_init = clone_sub.add_parser("init", parents=[global_flags])
    p_clone_init.add_argument("source", help="source channel, supergroup, or dialog")
    p_clone_init.add_argument(
        "--replace",
        action="store_true",
        help="supersede an incompatible or stale clone: archive its state and "
        "start a fresh destination pair",
    )
    p_clone_init.add_argument(
        "--no-comments",
        action="store_true",
        help="create a posts-only clone without a discussion-group peer",
    )
    p_clone_sync = clone_sub.add_parser("sync", parents=[global_flags])
    clone_sync_what = p_clone_sync.add_mutually_exclusive_group(required=True)
    clone_sync_what.add_argument(
        "source", nargs="?", help="source channel, supergroup, or dialog"
    )
    clone_sync_what.add_argument(
        "--all",
        action="store_true",
        help="sync every clone of this account in one run",
    )
    p_clone_sync.add_argument("--limit", type=int)
    p_clone_sync.add_argument(
        "--mirror-deletes",
        action="store_true",
        help="delete destination copies when source messages are deleted "
        "(default keeps deleted messages as an archive)",
    )
    p_clone_verify = clone_sub.add_parser("verify", parents=[global_flags])
    p_clone_verify.add_argument("source", help="source channel, supergroup, or dialog")
    p_clone_verify.add_argument(
        "--limit",
        type=int,
        help="verify only the most recent N messages per leg",
    )

    p_events = sub.add_parser(
        "events",
        help="Read, forward, and stream real-time Telegram events from the daemon",
        parents=[global_flags],
    )
    events_sub = p_events.add_subparsers(dest="events_command", required=True)

    def _add_event_filters(subparser: argparse.ArgumentParser) -> None:
        subparser.add_argument(
            "--name",
            dest="names",
            action="append",
            default=[],
            help="event name filter (repeatable), e.g. telegram.message_new",
        )
        subparser.add_argument(
            "--kind",
            dest="kinds",
            action="append",
            default=[],
            choices=["user", "group", "channel", "unknown"],
            help="chat kind filter (repeatable)",
        )
        subparser.add_argument(
            "--peer",
            dest="peers",
            action="append",
            type=int,
            default=[],
            help="marked peer id filter (repeatable)",
        )
        subparser.add_argument(
            "--incoming-only",
            dest="incoming_only",
            action="store_true",
            help="drop outgoing messages sent by this account",
        )

    p_ev_tail = events_sub.add_parser(
        "tail",
        help="Read recent events or follow the live socket",
        parents=[global_flags],
    )
    p_ev_tail.add_argument("--since", type=int, default=0)
    p_ev_tail.add_argument("--limit", type=int, default=50)
    p_ev_tail.add_argument("--follow", action="store_true")
    _add_event_filters(p_ev_tail)

    p_ev_hook = events_sub.add_parser(
        "webhook",
        help="Deliver events to an HTTP webhook with cursor tracking and DLQ",
        parents=[global_flags],
    )
    p_ev_hook.add_argument("--url", required=True, help="HTTP(S) webhook URL")
    p_ev_hook.add_argument("--consumer", help="stable cursor name for this consumer")
    p_ev_hook.add_argument(
        "--token-env",
        dest="token_env",
        help="env var holding a Bearer token (Grokbot / OpenClaw)",
    )
    p_ev_hook.add_argument(
        "--secret-env",
        dest="secret_env",
        help="env var holding a Standard Webhooks signing secret (whsec_...)",
    )
    p_ev_hook.add_argument("--max-retries", dest="max_retries", type=int, default=3)
    p_ev_hook.add_argument(
        "--once",
        action="store_true",
        help="deliver currently pending events and exit",
    )
    _add_event_filters(p_ev_hook)

    p_ev_dlq = events_sub.add_parser(
        "dlq",
        help="List or replay dead-lettered webhook events",
        parents=[global_flags],
    )
    p_ev_dlq.add_argument("--consumer", help="filter to one consumer name")
    p_ev_dlq.add_argument("--replay", action="store_true")
    p_ev_dlq.add_argument("--token-env", dest="token_env")
    p_ev_dlq.add_argument("--secret-env", dest="secret_env")

    p_ev_chan = events_sub.add_parser(
        "channel",
        help="Run a stdio Claude Code Channels MCP server backed by events.sock",
        parents=[global_flags],
    )
    _add_event_filters(p_ev_chan)
    return parser


def command_path(parser: argparse.ArgumentParser, args: argparse.Namespace) -> str:
    """The subcommand words the caller chose, e.g. `archive sync`.

    Each level names its own dest (`command`, `store_command`, ...), so the
    path is read off the tree rather than from a list kept beside it.
    """
    words: list[str] = []
    current: argparse.ArgumentParser | None = parser
    while current is not None:
        action = next(
            (
                item
                for item in current._actions
                if isinstance(item, argparse._SubParsersAction)
            ),
            None,
        )
        if action is None:
            break
        name = getattr(args, action.dest, None)
        if name is None:
            break
        words.append(name)
        current = action.choices.get(name)
    return " ".join(words)


@functools.cache
def shared_tree() -> argparse.ArgumentParser:
    return build_parser()


def command_key(args: argparse.Namespace) -> str:
    """The full command path of a parsed namespace, e.g. `archive sync`.

    The key of `tgcli.registry.COMMANDS` and of the journal's `command` field;
    read off a cached parse tree so no module needs the caller's parser.
    """
    return command_path(shared_tree(), args)
