"""CI shards run every collected test exactly once between them."""

from __future__ import annotations

import pytest
from hypothesis import given, settings, strategies as st

from tests import sharding


@settings(derandomize=True, deadline=None)
@given(
    ids=st.lists(st.text(min_size=1, max_size=6), unique=True, max_size=40),
    weights=st.dictionaries(st.text(min_size=1, max_size=6), st.floats(0, 100)),
    count=st.integers(1, 6),
)
def test_shards_partition_the_tests(ids, weights, count):
    shards = sharding.assign(ids, weights, count)

    assert len(shards) == len(ids)
    assert all(0 <= shard < count for shard in shards)
    assert shards == sharding.assign(list(ids), dict(weights), count)


def test_the_longest_tests_land_on_different_shards():
    weights = {"a": 40.0, "b": 30.0, "c": 20.0}
    shards = sharding.assign(["a", "b", "c", "d", "e"], weights, 3)

    assert len({shards[0], shards[1], shards[2]}) == 3


@pytest.mark.parametrize("spec", ["0/3", "4/3", "1/0", "a/b", "1", "1/3/4", ""])
def test_a_bad_shard_spec_is_refused(spec):
    with pytest.raises(ValueError):
        sharding.parse(spec)


def test_the_durations_report_is_read_per_test():
    report = (
        "1.50s call     tests/test_a.py::test_x\n"
        "0.30s setup    tests/test_a.py::test_x\n"
        "0.10s call     tests/test_b.py::test_y\n"
        "=== slowest durations ===\n"
    )

    assert sharding.durations(report) == {"tests/test_a.py::test_x": 1.8}


@settings(derandomize=True, deadline=None)
@given(
    ids=st.lists(st.text(min_size=1, max_size=6), unique=True, max_size=40),
    weights=st.dictionaries(st.text(min_size=1, max_size=6), st.floats(0, 100)),
    count=st.integers(1, 6),
)
def test_worker_order_is_a_deterministic_permutation(ids, weights, count):
    perm = sharding.order_for_workers(ids, weights, count)

    assert sorted(perm) == list(range(len(ids)))
    assert perm == sharding.order_for_workers(list(ids), dict(weights), count)


def test_worker_order_starts_each_slice_with_a_slow_test():
    ids = ["fast1", "fast2", "slow1", "fast3", "slow2", "fast4"]
    weights = {"slow1": 10.0, "slow2": 9.0}
    ordered = [ids[i] for i in sharding.order_for_workers(ids, weights, 2)]

    assert ordered[0] == "slow1"
    assert ordered[3] == "slow2"
