"""Network dispatch: one open session, one command, one result document.

The command's handler comes from `tgcli.registry`. Telethon rate-limit
errors are translated into the CLI's own error contract at this boundary.
"""

from __future__ import annotations

from telethon import errors as telethon_errors

from tgcli import registry, session, tg_errors
from tgcli.errors import RateLimitError


async def run_network(args, account) -> dict:
    from tgcli.archive import fast_read

    if (cached := fast_read.try_command(args, account)) is not None:
        return cached
    spec = registry.lookup(args)
    role = getattr(args, "session_role", None)
    try:
        async with session.client(
            account, mutation_safe=spec.mutation_safe(args), role=role
        ) as tg:
            return await spec.run(tg, args, account)
    except telethon_errors.TakeoutInitDelayError as exc:
        raise RateLimitError(
            f"takeout is unavailable for {exc.seconds}s; retry after {exc.seconds}s",
            retry_after=exc.seconds,
        ) from exc
    except tg_errors.FLOOD_ERRORS as exc:
        raise RateLimitError(
            f"rate limited for {exc.seconds}s", retry_after=exc.seconds
        ) from exc
