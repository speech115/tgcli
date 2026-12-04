"""One registry for preview-to-commit preflight, dispatch, audit, and finish.

Invariants of the handshake (tests: test_preview_commit, test_safety,
test_cli_mutate, test_prop_send_handshake, the clone init machine):

- H1. Nothing locks a commit. Telegram remembers what was delivered: `send`
  and `forward` reuse the preview's `random_id` (a repeat answers
  RANDOM_ID_DUPLICATE: `already_sent`), `edit` treats MESSAGE_NOT_MODIFIED
  as success, `delete` is idempotent, and `clone init` holds its own slot
  lock and re-adopts its destination by marker. So a commit that crashed can
  be run again, and two at once deliver once.
- H2. The before-audit is written before the mutation, and an unwritable
  audit blocks it; a preview is spent (its file removed) only after its
  result audit.
- H3. Outside the TTL a preview is refused. A new preview carries a new
  `random_id`, so a delivered but unconfirmed send or forward can repeat.
- H4. On a Mac that can show a dialog, a commit writes only after the owner
  clicks its button in a native dialog rendered from the stored preview,
  unless the owner's config sets `[commit] dialog = false`. Any other answer,
  no answer, or a dialog that fails blocks it before the before-audit, and
  the preview stays for a retry until its TTL.
"""

from __future__ import annotations

import argparse
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from tgcli import commit_prompt, deadline, desktop, safety
from tgcli.commands import (
    clone as clone_cmd,
    mutate as mutate_cmd,
    send as send_cmd,
)
from tgcli.config import Account
from tgcli.errors import PolicyError
from tgcli.parser import GLOBAL_DESTS, command_key

Run = Callable[[object, argparse.Namespace, Account], Awaitable[dict]]
BeforeAudit = Callable[[argparse.Namespace], dict]
AfterAudit = Callable[[argparse.Namespace, dict], dict]


@dataclass(frozen=True)
class Audit:
    before: BeforeAudit
    after: AfterAudit


@dataclass(frozen=True)
class Handshake:
    kind: str
    preview_call: Run
    commit_call: Run
    required: tuple[str, ...] = ()
    required_any: tuple[str, ...] = ()
    preview_error: str = ""
    requires_preview_flag: bool = True
    source_binding: str | None = None
    audit: Audit | None = None
    mutation_safe: bool = False


def _message_audit_before(args: argparse.Namespace) -> dict:
    details = {"preview_id": args.commit}
    if "random_id" in args.preview_payload:
        details["random_id"] = args.preview_payload["random_id"]
    return details


def _message_audit_after(args: argparse.Namespace, data: dict) -> dict:
    details = {"preview_id": args.commit, "message_id": data.get("message_id")}
    if "already_sent" in data:
        details["already_sent"] = data["already_sent"]
    return details


_MESSAGE_AUDIT = Audit(_message_audit_before, _message_audit_after)

HANDSHAKES = {
    "send": Handshake(
        kind="send",
        preview_call=lambda tg, args, _account: send_cmd.prepare(
            tg,
            args.chat,
            args.text,
            reply_to=args.reply_to,
            file=args.file,
            caption=args.caption,
            topic=args.topic,
            silent=args.silent,
            fmt=args.format or "md",
        ),
        commit_call=lambda tg, args, _account: send_cmd.commit(
            tg,
            args.commit,
            args.preview_payload,
        ),
        required=("chat",),
        required_any=("text", "file"),
        preview_error=(
            "send requires CHAT (TEXT | --file PATH) --preview or --commit PREVIEW_ID"
        ),
        audit=_MESSAGE_AUDIT,
    ),
    "edit": Handshake(
        kind="edit",
        preview_call=lambda tg, args, _account: mutate_cmd.prepare_edit(
            tg,
            args.chat,
            args.message_id,
            args.text,
            args.format or "plain",
        ),
        commit_call=lambda tg, args, _account: mutate_cmd.commit_edit(
            tg,
            args.commit,
            args.preview_payload,
        ),
        required=("chat", "message_id", "text"),
        preview_error=(
            "edit requires CHAT MESSAGE_ID TEXT --preview or --commit PREVIEW_ID"
        ),
        audit=_MESSAGE_AUDIT,
    ),
    "delete": Handshake(
        kind="delete",
        preview_call=lambda tg, args, _account: mutate_cmd.prepare_delete(
            tg,
            args.chat,
            args.message_id,
        ),
        commit_call=lambda tg, args, _account: mutate_cmd.commit_delete(
            tg,
            args.commit,
            args.preview_payload,
        ),
        required=("chat", "message_id"),
        preview_error=(
            "delete requires CHAT MESSAGE_ID --preview or --commit PREVIEW_ID"
        ),
        audit=_MESSAGE_AUDIT,
    ),
    "forward": Handshake(
        kind="forward",
        preview_call=lambda tg, args, _account: send_cmd.prepare_forward(
            tg,
            args.from_chat,
            args.message_id,
            args.chat,
            copy=args.copy,
            silent=args.silent,
        ),
        commit_call=lambda tg, args, _account: send_cmd.commit_forward(
            tg,
            args.commit,
            args.preview_payload,
        ),
        required=("from_chat", "message_id", "chat"),
        preview_error=(
            "forward requires FROM_CHAT MESSAGE_ID TO_CHAT --preview"
            " or --commit PREVIEW_ID"
        ),
        audit=_MESSAGE_AUDIT,
    ),
    "clone init": Handshake(
        kind="clone-init",
        preview_call=lambda tg, args, _account: clone_cmd.preview_init(
            tg,
            args.source,
            replace=args.replace,
            no_comments=args.no_comments,
        ),
        commit_call=lambda tg, args, account: clone_cmd.commit_init(
            tg,
            args.source,
            account.alias,
            args.preview_payload,
        ),
        requires_preview_flag=False,
        source_binding="source",
        mutation_safe=True,
    ),
}


def spec_for(args: argparse.Namespace) -> Handshake | None:
    return HANDSHAKES.get(command_key(args))


def is_commit(args: argparse.Namespace) -> bool:
    return bool(getattr(args, "commit", None))


def prepare(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Validate one registered handshake and begin a commit before config I/O."""
    spec = spec_for(args)
    if spec is None:
        return
    if is_commit(args):
        if _preview_arguments(args, spec):
            parser.error(
                f"{spec.kind.replace('-', ' ')} --commit accepts only a preview id"
            )
        safety.enforce_mutation_allowed(args.readonly)
        args.preview_payload = safety.begin_commit(args.commit, expected_kind=spec.kind)
        if spec.source_binding is not None:
            expected = getattr(args, spec.source_binding)
            if args.preview_payload.get(spec.source_binding) != expected:
                command = " ".join(
                    part for part in (args.command, spec.kind.split("-")[-1])
                )
                raise PolicyError(
                    f"{command} preview does not match this {spec.source_binding}"
                )
        return

    valid = (
        (not spec.requires_preview_flag or bool(getattr(args, "preview", False)))
        and all(_present(getattr(args, name, None)) for name in spec.required)
        and (
            not spec.required_any
            or any(_present(getattr(args, name, None)) for name in spec.required_any)
        )
    )
    if not valid:
        parser.error(spec.preview_error)


def _preview_arguments(args: argparse.Namespace, spec: Handshake) -> list[str]:
    """Command arguments typed beside `--commit`; the preview already fixed them.

    Derived from the parsed namespace, not listed per command: every argument
    of a handshake subcommand defaults to None/False, so anything else was
    typed and would be silently ignored by the commit.
    """
    keep = GLOBAL_DESTS | {"command", f"{args.command}_command", "commit"}
    if spec.source_binding is not None:
        keep |= {spec.source_binding}
    return [
        name
        for name, value in vars(args).items()
        if name not in keep and _present(value)
    ]


def mutation_safe(args: argparse.Namespace) -> bool:
    spec = spec_for(args)
    return (
        spec is not None
        and spec.mutation_safe
        and getattr(args, "commit", None) is not None
    )


async def dispatch(tg, args: argparse.Namespace, account: Account) -> dict | None:
    """Invoke the registered preview or commit call."""
    spec = spec_for(args)
    if spec is None:
        return None
    call = spec.commit_call if is_commit(args) else spec.preview_call
    return await call(tg, args, account)


_NOT_CONFIRMED = {
    "declined": "the owner declined this {kind} in the confirmation dialog",
    "unanswered": (
        "the owner did not answer the confirmation dialog for this {kind}"
        f" within {desktop.CONFIRM_TIMEOUT_S} s"
    ),
    "failed": "the confirmation dialog for this {kind} could not be shown",
}


def confirm(args: argparse.Namespace, account: Account, *, dialog: bool) -> None:
    """On the owner's Mac, ask in a native dialog before a commit writes.

    The dialog shows the stored preview, so nothing typed at commit time
    changes what the owner approves. Its wait is not counted against
    `--timeout`.
    """
    spec = spec_for(args)
    if spec is None or not is_commit(args):
        return
    if not dialog or not desktop.dialog_available():
        return
    prompt = commit_prompt.render(args.preview_payload, account.alias)
    with deadline.paused():
        answer = desktop.confirm(prompt.title, prompt.message, prompt.button)
    if answer == "confirmed":
        return
    reason = _NOT_CONFIRMED[answer].format(kind=spec.kind.replace("-", " "))
    raise PolicyError(
        f"{reason}; nothing reached Telegram. The preview stays valid until it"
        " expires; commit it again only if the owner asks"
    )


def audit_before(args: argparse.Namespace, account: Account) -> None:
    spec = spec_for(args)
    if spec is None or not is_commit(args) or spec.audit is None:
        return
    safety.append_audit(
        spec.kind,
        account.alias,
        spec.audit.before(args),
    )


def audit_after(args: argparse.Namespace, account: Account, data: dict) -> None:
    spec = spec_for(args)
    if spec is None or not is_commit(args) or spec.audit is None:
        return
    safety.append_audit(
        f"{spec.kind}-result",
        account.alias,
        spec.audit.after(args, data),
    )


def finish(args: argparse.Namespace) -> None:
    """Spend a successfully committed preview, so it can never commit again."""
    if spec_for(args) is not None and is_commit(args):
        safety.finish_commit(args.commit)


def _present(value: object) -> bool:
    return value is not None and value is not False
