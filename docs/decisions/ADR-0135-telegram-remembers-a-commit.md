# ADR-0135: Telegram remembers a commit

Status: Accepted

## Context

A preview → commit handshake walked each preview through four files
(`.json`, `.pending`, `.attempted`, `.used`), held an `flock` on `.pending`
for the life of the commit, and renamed an expired `.pending` back to
`.json`. Every step guarded a real past bug (#217, #404, #504), but all of
them protected one thing Telegram already guarantees: a send or forward
carries the preview's `random_id`, and Telegram answers a repeat with
RANDOM_ID_DUPLICATE. `edit` already treats MESSAGE_NOT_MODIFIED as success,
`delete` is idempotent, and `clone init` takes its own slot lock and
re-adopts its destination by marker.

On the owner's Mac, in the 30 days to 29 November 2026, the handshake
committed 36 sends and 2 edits, while 39 previews from July–September sat
`.pending` for good and 957 `.used` files had piled up.

## Decision

- A preview is one `.json` file. `begin_commit` reads and checks it and
  changes nothing; `finish_commit` removes it, so a finished preview reads
  "already used". No lock, no rename.
- Two commits of one preview at once both go to Telegram, which delivers one
  message. A crashed commit is run again
  the same way.
- `forward` keeps its "attempted" flag (#504), now as a field inside the
  preview, so a retry after a lost answer skips the content check and lets
  the `random_id` answer.
- Making a preview prunes preview files past their deadline and the leftovers
  of the old bookkeeping.

## Consequences

The "preview commit already in progress" exit is gone. The exhaustive
preview/commit model in `tests/models` modelled the lock and is removed; the
send handshake property test now checks that a spent preview is gone and a
live one stays 0600.

Checked on live Telegram (vermassov, Saved Messages, 29 November 2026): two
simultaneous SendMessage requests with one `random_id`, then two more from a
new process, produced one message. All four answers were ordinary `Updates`,
not RANDOM_ID_DUPLICATE, so a repeat is not always reported as
`already_sent`; what matters, one delivery, holds.
