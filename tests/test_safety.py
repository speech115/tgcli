import os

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


def test_audit_write_error_is_a_policy_block(monkeypatch, tmp_path):
    monkeypatch.setattr(safety, "audit_path", lambda: tmp_path)

    with pytest.raises(PolicyError, match="cannot write audit record"):
        safety.append_audit("send", "main", {"chat": "@alice"})


def test_append_audit_creates_0600_file_in_0700_state_root(wide_umask):
    safety.append_audit("send", "main", {"chat": "@alice"})

    path = safety.audit_path()
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700


def test_append_audit_repairs_a_loose_existing_file(wide_umask):
    path = safety.audit_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    os.chmod(path, 0o666)

    safety.append_audit("send", "main", {"chat": "@alice"})

    assert path.stat().st_mode & 0o777 == 0o600
    assert len(path.read_text().splitlines()) == 1


def test_append_audit_chmod_failure_is_fail_open(monkeypatch):
    """Permission repair is protection, not a new failure mode."""

    def deny(path, mode, *args, **kwargs):
        raise PermissionError("chmod denied")

    monkeypatch.setattr("tgcli.state_paths.os.chmod", deny)

    safety.append_audit("send", "main", {"chat": "@alice"})

    assert len(safety.audit_path().read_text().splitlines()) == 1
