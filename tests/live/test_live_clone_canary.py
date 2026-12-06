"""Opt-in live clone canary verification across Premium and non-Premium accounts.

Run explicitly:

    TGCLI_LIVE_CLONE_CANARY=1 .venv/bin/pytest tests/live/test_live_clone_canary.py -q

Uses `main` (Premium) and `teamsyncsage` (non-Premium) by default; never touches
`recklessou`. Runs strictly read-only (`TGCLI_READONLY=1`) unless write tests are
explicitly requested.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tgcli.clone import capabilities
from tgcli.config import load_config, resolve_account
from tgcli.session import client as open_client

pytestmark = pytest.mark.skipif(
    os.environ.get("TGCLI_LIVE_CLONE_CANARY") != "1",
    reason="live clone canary is opt-in (TGCLI_LIVE_CLONE_CANARY=1)",
)

PREMIUM_ACCOUNT = os.environ.get("TGCLI_CANARY_PREMIUM", "main")
FREE_ACCOUNT = os.environ.get("TGCLI_CANARY_FREE", "teamsyncsage")


def _run_tg(account: str, *argv: str) -> subprocess.CompletedProcess[str]:
    assert account != "recklessou", "recklessou must never be used for canary tests"
    env = os.environ.copy()
    env.pop("TGCLI_STATE_DIR", None)
    env["TGCLI_READONLY"] = "1"
    return subprocess.run(
        [Path(sys.executable).with_name("tg"), "--account", account, *argv],
        capture_output=True,
        env=env,
        text=True,
        timeout=120,
    )


@pytest.mark.asyncio
async def test_live_capabilities_match_premium_and_non_premium_accounts(monkeypatch):
    monkeypatch.delenv("TGCLI_STATE_DIR", raising=False)
    cfg = load_config()
    for alias, expected_premium in (
        (PREMIUM_ACCOUNT, True),
        (FREE_ACCOUNT, False),
    ):
        assert alias != "recklessou"
        acc = resolve_account(cfg, alias)
        async with open_client(acc) as tg:
            me = await tg.get_me()
            caps = await capabilities.refresh(tg, me)
        assert caps.premium is expected_premium
        assert caps.caption_limit == (4096 if expected_premium else 1024)
        assert caps.message_limit == (8192 if expected_premium else 4096)
        assert caps.max_file_parts == (8000 if expected_premium else 4000)
        assert caps.forwarded_count_max == 100


def test_live_clone_verify_on_main_canary_channel():
    result = _run_tg(
        PREMIUM_ACCOUNT, "--json", "clone", "verify", "-1003974013967", "--limit", "20"
    )
    assert result.returncode == 0, result.stderr or result.stdout
    report = json.loads(result.stdout)
    assert report["ok"] is True
    assert report["checked_posts"] > 0
    assert report["missing"] == []
    assert report["mismatches"] == []
