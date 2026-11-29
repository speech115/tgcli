# ADR-0133: A kept connection for short reads

Status: Accepted

## Context

Agents run `tg read`, `dialogs`, `search`, `message`, `info` and `resolve`
thousands of times a month, usually several in a row. Each run was a new
process that imported Telethon, opened the session file, connected over TCP
and spent three Telegram round trips (the layer handshake, its salt resend
and the authorization check) before the one or two requests the command
itself needs, then disconnected. The command's own work was the smaller part
of the wait. The phone's tg-mcp already avoids this with `tg-serve`, which
holds one session for its whole life; a `tg` typed by an agent on the Mac had
no such path.

## Decision

`tg` asks a keeper first. The console script is `tgcli.keep:entrypoint`,
which imports only the standard library and `tgcli.config`. For a command in
`keep.KEPT` it sends the argv and the caller's `TGCLI_*` variables to a unix
socket under `STATE/keep/`, prints the reply and exits with its code. When no
keeper answers, it starts one (`python -m tgcli.serve --keep SECONDS`,
detached) and asks again; if that fails for any reason, the command runs in
this process exactly as before.

- **Reads only.** `KEPT` is the six read commands. They change nothing, so a
  request whose reply was lost is safe to run again in the caller. Writes,
  `run`, and every long command keep their own process, their own lock and
  their streamed stderr. The keeper checks the command itself after parsing
  and declines anything else, so the client's quick argv scan is only a
  routing hint.
- **One request is one `cli.main`.** The keeper runs the same lifecycle as
  `tg-serve`: parsing, preflight, the deadline, the journal row. Pacing,
  flood handling and the per-method cooldown files are the client's own and
  do not change.
- **It never outlives its use.** The keeper exits after `TGCLI_KEEP` seconds
  without a request (default 300; `0` disables the whole path). No launchd
  job and no install step: the first read starts it.
- **It never blocks another `tg`.** The keeper holds the session lock, so
  `session_file_lock` asks a live keeper to release before it reports a busy
  session, and waits `RELEASE_GRACE_SECONDS` for it even for callers that do
  not wait at all. The request goes over the socket and, when that gets no
  answer, through a `NAME.release` file the keeper looks for once a second,
  so a process that cannot reach the socket still gets the session.
  `lock_held` reports a kept session as free for the same reason: the next
  command will get it.
- **It never serves stale state.** A request carries a fingerprint of the
  installed package; a keeper started from other code declines and exits, so
  an auto-update takes effect on the next call. A keeper that sees the wall
  clock jump ahead of the monotonic clock (the machine slept) declines and
  exits instead of using a connection that may be dead.
- **It serves only its own session.** A request whose `--account`,
  `TGCLI_ACCOUNT` or `--session-role` resolves to another session, or whose
  `TGCLI_CONFIG` or `TGCLI_STATE_DIR` differs from the keeper's, is declined.
  Each request runs under the caller's `TGCLI_*` variables, which are put
  back afterwards.
- **The caller's `--timeout` and signals still hold.** `tg` counts the
  command's `--timeout` (60 s by default) from its own start, through the
  wait for a busy or starting keeper, and reports TIMEOUT itself when it runs
  out. The keeper watches each request's connection: when the caller goes
  away (it timed out, was interrupted or killed) the request stops as a
  Ctrl-C would, journaled INTERRUPTED, and the keeper exits; a request whose
  caller left before it started is skipped without a row.
- **A keeper starts only on a free session.** If another process holds the
  session lock the keeper exits at once (`KEEP_BUSY`) and the command waits
  for the lock itself, with the usual note.

The socket, the lock and the release file live in `STATE/keep/` (0700), the
same trust boundary as the session file itself.

## Consequences

- A second and later read in a burst costs a small process start plus the
  command's own round trips.
- For a kept read, stderr arrives when the command ends, not while it runs.
- `duration_ms` in the journal measures the command inside the keeper and no
  longer includes process start.
- "No daemons" becomes "no standing daemons": a keeper is a child of use that
  ends by itself.
