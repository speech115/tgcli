"""Local clone status listing without importing Telethon."""

from __future__ import annotations

from tgcli.clone import lookup, state, statedb
from tgcli.errors import PolicyError


def _entry(s: state.CloneState, slot_id: str) -> dict:
    """``slot_id`` is the file the state was read from: a pre-kind-aware slot
    keeps its kind-blind name until the next init/sync migrates it."""
    return {
        "clone_id": slot_id,
        "source": {
            "id": s.source_peer_id,
            "title": s.source_title,
            "kind": s.source_kind,
        },
        "destination": {
            "id": s.destination_peer_id,
            "title": s.destination_title,
            "username": s.destination_username,
        },
        "cursor": s.cursor,
        "copied": len(s.id_map),
        "created_at": s.created_at,
        "last_synced_at": s.last_synced_at,
        "retry_not_before": s.retry_not_before,
        "comments": s.comments,
        "discussion_linked": s.discussion_linked,
        "schema_version": statedb.SCHEMA_VERSION,
        "integrity": "ok",
    }


def half_initialized(entry: dict) -> bool:
    """Comments were planned for this clone but its group was never linked.

    A `clone init --commit` that floods on `SetDiscussionGroup` creates the
    destination and stops there; `clone sync` then refuses and nothing in the
    listing said why (#170).
    """
    return entry["comments"] == "enabled" and entry["discussion_linked"] is False


def _unreadable_entry(clone_id: str) -> dict:
    probe = state.probe(clone_id)
    return {
        "clone_id": clone_id,
        "source": {"id": None, "title": None, "kind": None},
        "destination": {"id": None, "title": None, "username": None},
        "cursor": None,
        "copied": None,
        "created_at": None,
        "last_synced_at": None,
        "retry_not_before": None,
        "comments": None,
        "discussion_linked": None,
        "schema_version": probe["schema_version"],
        "integrity": probe["integrity"],
        "unreadable": True,
    }


def list_clones(source: str | None = None) -> dict:
    entries = []
    for clone_id in lookup.slot_ids():
        try:
            loaded = state.load(clone_id)
        except PolicyError:
            if source is None:
                entries.append(_unreadable_entry(clone_id))
            continue
        if loaded is None or not lookup.matches(loaded, source):
            continue
        entries.append(_entry(loaded, clone_id))
    entries.sort(key=lambda entry: entry["created_at"] or "")
    return {"clones": entries}
