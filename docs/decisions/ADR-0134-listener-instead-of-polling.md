# ADR-0134: A listener instead of polling

Status: Accepted

## Context

Every `tg` connects, proves its login, asks, and disconnects. On the owner's
Mac that added up to about 1,800 fresh connections a day (journal, November
2026). One private chat on `vermassov` was read 8,662 times in the week of
22–29 November, once a minute, while it received 6 messages. The archive was
brought up to date by hourly `archive sync` runs. To Telegram the account
looked like a client that logs in every minute, not like a phone that stays
connected.

tgcli built every client with `receive_updates=False`, so it never took the
updates Telegram pushes for free over an open connection. An earlier listener
for clones (`clone-watch`, October–November 2026) was removed: on each pushed
message it ran a whole clone sync, and those runs hit flood waits.

## Decision

`tg-serve --account ALIAS --listen` holds the account's session for good as a
keeper (ADR-0133) whose client takes pushed updates.

- **A push is a hint, the cursor is the truth.** The listener stores nothing
  from a push. It runs the ordinary `archive sync`, which reads the archive's
  changes cursor, so a push that never came, a disconnect, or a stretch while
  the session was lent out is caught up by the next sync.
- **When it syncs.** When it first takes the session; when pushed message updates go
  quiet for 2 s (or 10 s into a burst), at most once every 30 s; and every
  15 minutes regardless, counted on the wall clock too, since the monotonic
  clock stops while the Mac sleeps: waking from a long sleep syncs at once. Each sync stops after 20 s (`--max-runtime`), inside
  a kept read's 60 s default timeout, and one that left work runs again
  after the gap. Taking the session back from a borrower is no
  reason of its own: a session lent every minute would otherwise poll again,
  and a stretch it missed is caught up within 15 minutes. Only message updates count: new, edited and deleted
  messages in private chats and basic groups, and in channels and groups the
  archive has opted in. Typing, status and read receipts do not.
- **One holder per session.** The listener is the keeper, so kept reads go to
  it and nothing else holds the session alongside it. Any other `tg` asks it
  to let go exactly as it asks a keeper; the listener waits until the
  borrower has taken and released the session and takes it back. A
  short-lived keeper found holding the session is told to go.
- **It retires for new code.** The listener exits when the installed package
  changes or after the machine slept (it then reconnects); a supervisor such
  as launchd with `KeepAlive` starts the new code.

## Consequences

- The minute poll becomes a kept read over the listener's connection, and the
  archive is current within seconds instead of within the hour.
- Telethon's update machinery runs in the listener: on connect it asks for
  the update state, and it fetches differences for gaps on its own. These
  requests are Telethon's, not paced by tgcli; deploy per account and watch
  the journal and flood cooldowns before adding the next one.
- A `tg` older than ADR-0133 does not ask a keeper to let go; it waits for
  the lock and times out. Run the listener only from an install whose other
  callers are as new as it is (the listener runs the installed code, so this
  holds once the install updates).
- An account whose session another job takes every minute (a recurring
  `run`) lends it more than it holds it; the listener helps most on an
  account that kept reads and hourly jobs use, such as `vermassov`.
- "No daemons" becomes "one optional listener per account".
