import stat

import pytest

from tests.fakes.clone import corrupt_slot, save_under
from tgcli.clone import state
from tgcli.errors import PolicyError


def _fresh() -> state.CloneState:
    return state.CloneState.new(
        account_user_id=100000001,
        source_peer_id=1234567890,
        source_title="Example Channel",
    )


def test_resolve_slot_migrates_across_a_channel_kind_toggle(tmp_path, monkeypatch):
    """A legacy megagroup slot is still found when asked for as its forum
    toggle: same peer class, same channel_id, same slot."""
    monkeypatch.setenv("TGCLI_STATE_DIR", str(tmp_path))
    legacy_id = state._kind_blind_clone_id(1, 2)
    saved = state.CloneState.new(
        account_user_id=1,
        source_peer_id=2,
        source_title="Team chat",
        source_kind="megagroup",
    )
    save_under(saved, legacy_id)

    canonical_id = state.resolve_slot(1, 2, "forum")

    assert canonical_id == state.clone_id(1, 2, "forum")
    assert not state.path_for(legacy_id).exists()
    assert state.load(canonical_id) is not None


def test_resolve_slot_ignores_a_legacy_slot_of_a_different_kind(tmp_path, monkeypatch):
    """A numeric-id collision across kinds (a bug kind-aware slots fix) must not
    make one kind's resolution silently adopt the other kind's slot."""
    monkeypatch.setenv("TGCLI_STATE_DIR", str(tmp_path))
    legacy_id = state._kind_blind_clone_id(1, 2)
    saved = state.CloneState.new(
        account_user_id=1,
        source_peer_id=2,
        source_title="A dialog",
        source_kind="dialog",
    )
    save_under(saved, legacy_id)

    canonical_id = state.resolve_slot(1, 2, "broadcast")

    assert canonical_id == state.clone_id(1, 2, "broadcast")
    assert state.load(canonical_id) is None
    assert state.path_for(legacy_id).exists()


def test_resolve_slot_leaves_a_corrupt_legacy_slot_for_manual_repair(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("TGCLI_STATE_DIR", str(tmp_path))
    legacy_id = state._kind_blind_clone_id(1, 2)
    state.clones_dir().mkdir(parents=True)
    state.path_for(legacy_id).write_bytes(b"not a sqlite database")

    canonical_id = state.resolve_slot(1, 2, "broadcast")

    assert canonical_id == state.clone_id(1, 2, "broadcast")
    assert state.load(canonical_id) is None
    assert state.path_for(legacy_id).exists()


def _forum() -> state.CloneState:
    return state.CloneState.new(
        account_user_id=1, source_peer_id=2, source_title="Forum", source_kind="forum"
    )


def _assert_load_fails(saved: state.CloneState, *statements: str) -> None:
    corrupt_slot(saved, *statements)
    with pytest.raises(PolicyError, match="invalid"):
        state.load(saved.clone_id)


def test_invalid_source_kind_is_policy_error():
    _assert_load_fails(_fresh(), "UPDATE meta SET source_kind = 'unknown'")


def test_state_rejects_unknown_destination_kind():
    _assert_load_fails(_fresh(), "UPDATE meta SET destination_kind = 'group'")


@pytest.mark.parametrize(
    ("source_topic_id", "destination_topic_id"),
    [
        (1, 1001),
        (2, 1),
        (2, 0),
        (2, -1),
        (2_147_483_648, 1001),
        (7, 2_147_483_648),
    ],
)
def test_state_rejects_topic_ids_outside_the_tl_range(
    source_topic_id, destination_topic_id
):
    _assert_load_fails(
        _forum(),
        f"INSERT INTO topic_map VALUES ({source_topic_id}, {destination_topic_id})",
    )


def test_record_topic_rejects_duplicate_destination():
    saved = _forum()
    saved.record_topic(2, 1001)

    with pytest.raises(ValueError, match="invalid topic mapping"):
        saved.record_topic(3, 1001)

    assert saved.topic_map == {2: 1001}


def test_save_writes_private_file():
    s = _fresh()
    state.save(s)
    mode = stat.S_IMODE(state.path_for(s.clone_id).stat().st_mode)
    assert mode == 0o600


def test_a_database_without_its_meta_row_is_policy_error():
    saved = _fresh()
    corrupt_slot(saved, "DELETE FROM meta")

    with pytest.raises(PolicyError, match="no meta row"):
        state.load(saved.clone_id)


def test_enabled_comments_without_a_discussion_source_fail_to_load():
    saved = _fresh()
    saved.comments = state.Comments.ENABLED
    _assert_load_fails(saved)


def test_a_discussion_map_without_enabled_comments_fails_to_load():
    saved = _fresh()
    saved.record_discussion_mapping(1, 2)
    _assert_load_fails(saved)


@pytest.mark.parametrize("table", ["id_map", "anchor_map"])
@pytest.mark.parametrize(
    ("source", "dest"),
    [(1, 0), (1, -1), (1, 2_147_483_648), (0, 5), (-1, 5), (2_147_483_648, 5)],
)
def test_map_ids_outside_the_tl_range_fail_to_load(table, source, dest):
    _assert_load_fails(_fresh(), f"INSERT INTO {table} VALUES ({source}, {dest})")


@pytest.mark.parametrize(
    "value",
    ["'soon'", "'2026-07-15T12:00:00'", "42", "'2026-07-15T12:00:00+25:00'"],
)
def test_an_invalid_or_naive_retry_not_before_fails_to_load(value):
    _assert_load_fails(_fresh(), f"UPDATE meta SET retry_not_before = {value}")


def test_supersede_missing_slot_is_noop():
    assert state.supersede("b" * 64) == []
    assert not state.path_for("b" * 64).exists()
