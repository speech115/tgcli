"""Split the collected tests into CI shards of about equal run time.

`TGCLI_TEST_SHARD=K/N` keeps shard K of N (1-based). Every shard collects the
same tests, and the split depends only on their ids and `durations.json`, so
the N shards together run each test exactly once. A test missing from
`durations.json` counts as short; a stale file only unbalances the shards.
Refresh it with `uv run python -m tests.sharding` after a full run with
`--durations=0` piped in.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

DURATIONS = Path(__file__).with_name("durations.json")
SHORT = 0.05
SPEC = re.compile(r"^([1-9][0-9]*)/([1-9][0-9]*)$")


def parse(spec: str) -> tuple[int, int]:
    match = SPEC.match(spec)
    if not match or int(match[1]) > int(match[2]):
        raise ValueError(f"TGCLI_TEST_SHARD must be K/N with 1 <= K <= N: {spec!r}")
    return int(match[1]), int(match[2])


def load() -> dict[str, float]:
    return json.loads(DURATIONS.read_text()) if DURATIONS.exists() else {}


def assign(ids: list[str], weights: dict[str, float], count: int) -> list[int]:
    """The 0-based shard of each id: longest first onto the least loaded."""
    loads = [0.0] * count
    shard = [0] * len(ids)
    order = sorted(range(len(ids)), key=lambda i: (-weights.get(ids[i], SHORT), ids[i]))
    for i in order:
        target = min(range(count), key=lambda k: (loads[k], k))
        shard[i] = target
        loads[target] += weights.get(ids[i], SHORT)
    return shard


def order_for_workers(
    ids: list[str], weights: dict[str, float], count: int
) -> list[int]:
    """Index permutation that balances xdist worksteal's contiguous worker slices."""
    if count <= 1 or len(ids) <= 1:
        return list(range(len(ids)))
    remaining = len(ids)
    caps: list[int] = []
    for i in range(count):
        size = remaining // (count - i)
        caps.append(size)
        remaining -= size
    buckets: list[list[int]] = [[] for _ in range(count)]
    loads = [0.0] * count
    order = sorted(range(len(ids)), key=lambda i: (-weights.get(ids[i], SHORT), ids[i]))
    for i in order:
        target = min(
            (k for k in range(count) if len(buckets[k]) < caps[k]),
            key=lambda k: (loads[k], k),
        )
        buckets[target].append(i)
        loads[target] += weights.get(ids[i], SHORT)
    return [i for bucket in buckets for i in bucket]


def durations(report: str) -> dict[str, float]:
    """Per-test seconds (setup, call and teardown) from `--durations=0`."""
    found: dict[str, float] = {}
    for line in report.splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[0].endswith("s") and "::" in parts[2]:
            try:
                seconds = float(parts[0][:-1])
            except ValueError:
                continue
            found[parts[2]] = found.get(parts[2], 0.0) + seconds
    return {k: round(v, 2) for k, v in sorted(found.items()) if v >= 0.2}


if __name__ == "__main__":
    DURATIONS.write_text(json.dumps(durations(sys.stdin.read()), indent=1) + "\n")
