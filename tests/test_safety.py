import json
import os
import time
from datetime import UTC, datetime, timedelta

import pytest

from tgcli import safety
from tgcli.errors import PolicyError


@pytest.mark.parametrize(
    ("readonly", "environment"),
    [
        (True, {}),
        (False, {"TGCLI_READONLY": "1"}),
        (False, {"TGCLI_NO_SEND": "1"}),
    ],
)
def test_mutation_kill_switches_raise_policy_error(monkeypatch, readonly, environment):
    for key, value in environment.items():
        monkeypatch.setenv(key, value)

    with pytest.raises(PolicyError):
        safety.enforce_mutation_allowed(readonly)


def test_preview_expires_after_five_minutes_and_finished_commit_is_single_use():
    now = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)
    preview = safety.create_preview({"chat": "@alice", "text": "hello"}, now=now)

    assert preview["preview_id"].startswith("p_")
    assert preview["expires_at"] == "2026-07-10T12:05:00+00:00"
    assert safety.begin_commit(preview["preview_id"], now=now) == {
        "chat": "@alice",
        "text": "hello",
    }
    safety.finish_commit(preview["preview_id"])
    with pytest.raises(PolicyError, match="already used or does not exist"):
        safety.begin_commit(preview["preview_id"], now=now)


def test_create_preview_writes_mode_0600():
    preview = safety.create_preview({"chat": "@alice", "text": "secret"})
    path = safety.previews_dir() / f"{preview['preview_id']}.json"
    assert path.stat().st_mode & 0o777 == 0o600


def test_expired_preview_is_blocked():
    now = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)
    preview = safety.create_preview({"chat": "@alice", "text": "hello"}, now=now)

    with pytest.raises(PolicyError, match="expired"):
        safety.begin_commit(preview["preview_id"], now=now + timedelta(seconds=301))


def test_begin_commit_expected_kind_preserves_a_mismatched_preview():
    preview = safety.create_preview({"kind": "clone-init", "source": "@source"})

    with pytest.raises(PolicyError, match="preview does not match send"):
        safety.begin_commit(preview["preview_id"], expected_kind="send")

    preview_path = safety.previews_dir() / f"{preview['preview_id']}.json"
    assert preview_path.exists()
    assert safety.begin_commit(preview["preview_id"]) == {
        "kind": "clone-init",
        "source": "@source",
    }


def test_begin_commit_enforces_ttl_and_id_shape():
    preview = safety.create_preview({"kind": "send"})
    late = datetime.now(UTC) + timedelta(minutes=6)

    with pytest.raises(PolicyError):
        safety.begin_commit(preview["preview_id"], now=late)
    with pytest.raises(PolicyError):
        safety.begin_commit("p_missing")
    with pytest.raises(PolicyError):
        safety.begin_commit("../etc/passwd")


def test_finish_commit_rejects_invalid_preview_id_before_filesystem_access(monkeypatch):
    def unexpected_filesystem_access():
        raise AssertionError("finish_commit should validate before filesystem access")

    monkeypatch.setattr(safety, "previews_dir", unexpected_filesystem_access)

    with pytest.raises(PolicyError, match="already used or does not exist"):
        safety.finish_commit("../etc/passwd")


def test_audit_write_error_is_a_policy_block(monkeypatch, tmp_path):
    monkeypatch.setattr(safety, "audit_path", lambda: tmp_path)

    with pytest.raises(PolicyError, match="cannot write audit record"):
        safety.append_audit("send", "main", {"preview_id": "p_test"})


def test_append_audit_creates_0600_file_in_0700_state_root(wide_umask):
    safety.append_audit("send", "main", {"preview_id": "p_test"})

    path = safety.audit_path()
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700


def test_append_audit_repairs_a_loose_existing_file(wide_umask):
    path = safety.audit_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    os.chmod(path, 0o666)

    safety.append_audit("send", "main", {"preview_id": "p_test"})

    assert path.stat().st_mode & 0o777 == 0o600
    assert len(path.read_text().splitlines()) == 1


def test_append_audit_chmod_failure_is_fail_open(monkeypatch):
    """Permission repair is protection, not a new failure mode."""

    def deny(path, mode, *args, **kwargs):
        raise PermissionError("chmod denied")

    monkeypatch.setattr("tgcli.state_paths.os.chmod", deny)

    safety.append_audit("send", "main", {"preview_id": "p_test"})

    assert len(safety.audit_path().read_text().splitlines()) == 1


def test_create_preview_directory_is_0700_under_wide_umask(wide_umask):
    safety.create_preview({"chat": "@alice", "text": "hello"})

    assert safety.previews_dir().stat().st_mode & 0o777 == 0o700


def test_begin_commit_rejects_a_naive_expiry(tmp_path, monkeypatch):
    monkeypatch.setenv("TGCLI_STATE_DIR", str(tmp_path))
    directory = safety.previews_dir()
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "p_naive2.json").write_text(
        json.dumps({"payload": {"kind": "send"}, "expires_at": "2026-07-26T12:00:00"})
    )

    with pytest.raises(PolicyError):
        safety.begin_commit("p_naive2")


def test_a_committed_preview_leaves_no_file_and_a_retry_before_finish_is_allowed():
    preview = safety.create_preview({"kind": "send", "random_id": 7})
    path = safety.previews_dir() / f"{preview['preview_id']}.json"

    first = safety.begin_commit(preview["preview_id"], expected_kind="send")
    again = safety.begin_commit(preview["preview_id"], expected_kind="send")

    assert first == again == {"kind": "send", "random_id": 7}
    safety.finish_commit(preview["preview_id"])
    assert not path.exists()


def test_mark_attempted_is_kept_in_the_preview_and_stays_private(wide_umask):
    preview = safety.create_preview({"kind": "forward"})
    safety.mark_attempted(preview["preview_id"])

    path = safety.previews_dir() / f"{preview['preview_id']}.json"
    assert safety.begin_commit(preview["preview_id"])["attempted"] is True
    assert path.stat().st_mode & 0o777 == 0o600


def test_a_new_preview_prunes_expired_previews_and_old_bookkeeping():
    old = safety.create_preview({"kind": "send"})
    directory = safety.previews_dir()
    stale = directory / f"{old['preview_id']}.json"
    hour_ago = time.time() - 3600
    os.utime(stale, (hour_ago, hour_ago))
    for suffix in (".pending", ".used", ".attempted"):
        (directory / f"p_legacy{suffix}").write_text("{}")

    fresh = safety.create_preview({"kind": "send"})

    assert sorted(path.name for path in directory.iterdir()) == [
        f"{fresh['preview_id']}.json"
    ]
