"""Archive completeness, checked on every reachable state of a bounded world.

`tests/models/archive_model.py` drives the real `archive sync` and
`archive backfill` code through every order of posts, edits, lost updates
and failed requests the bounds allow, and from each state requires that
clean runs still reach a store holding every message of the chat. Each
past bug is put back to show the explorer finds it.
"""

from __future__ import annotations

from tests.models.archive_model import Bounds, explore
from tgcli.archive import sync as sync_mod


def test_no_order_of_posts_edits_and_lost_updates_loses_a_message():
    result = explore(Bounds(faults=()))

    assert result.violation is None, (result.violation, result.missing)
    assert result.states > 1000


def test_no_failed_request_loses_a_message():
    result = explore(Bounds(history=2, page=1))

    assert result.violation is None, (result.violation, result.missing)
    assert result.states > 1000


def test_explorer_finds_the_edit_that_moved_a_chats_range(monkeypatch):
    apply_events = sync_mod.apply_events

    def edits_move_the_range(conn, events, **kwargs):
        as_new = [
            {**event, "type": "message_new"}
            if event.get("type") == "message_edit"
            else event
            for event in events
        ]
        return apply_events(conn, as_new, **kwargs)

    monkeypatch.setattr(sync_mod, "apply_events", edits_move_the_range)

    result = explore(Bounds(faults=(), synced_first=True))

    assert result.violation == ("edit 1",)
    assert result.missing == (2, 3, 4, 5)


def test_explorer_finds_the_first_sync_that_skipped_backfilled_chats(monkeypatch):
    dialogs_behind = sync_mod._dialogs_behind

    async def not_on_the_first_sync(tg, conn, *, stored_only=False):
        return [] if stored_only else await dialogs_behind(tg, conn)

    monkeypatch.setattr(sync_mod, "_dialogs_behind", not_on_the_first_sync)

    result = explore(Bounds(faults=()))

    assert result.violation == ("backfill --limit 2", "post 6")
    assert result.missing == (6,)
