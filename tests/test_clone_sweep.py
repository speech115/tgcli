"""One failed request never changes what a clone ends up holding.

`tests/models/clone_sweep.py` runs the real `tg clone sync`, fails each
request of the run in each way a request can fail, and requires that clean
runs afterwards reach exactly what a run without failures produces.
"""

from __future__ import annotations

import pytest
from hypothesis import given, settings

from tests.fakes import clone_world
from tests.fakes.clone import (
    CloneForumClient,
    CloneReuploadClient,
    message,
    seed_clone,
    topic_create,
)
from tests.models.clone_sweep import Scenario, faulty, sweep, world_scenario
from tests.test_cli_clone_caption import PHOTO, CaptionClient


def _scenario(name, base, messages, **seed) -> Scenario:
    client = faulty(base)

    def make():
        seed_clone(**seed)
        return client(messages())

    return Scenario(name, make)


POSTS = _scenario(
    "three text posts",
    CloneReuploadClient,
    lambda: [message(2, message="two"), message(3, message="three"), message(4)],
)
ALBUM = _scenario(
    "an album of two photos, then a post",
    CloneReuploadClient,
    lambda: [
        message(2, media=PHOTO, message="a", grouped_id=5),
        message(3, media=PHOTO, message="b", grouped_id=5),
        message(4, message="four"),
    ],
)
LONG_CAPTION = _scenario(
    "a photo with a 1400-character caption, then a post",
    CaptionClient,
    lambda: [
        message(2, media=PHOTO, message="a" * 900 + "\n" + "c" * 500),
        message(3, message="three"),
    ],
)
NEW_TOPIC = _scenario(
    "a new forum topic, then a post",
    CloneForumClient,
    lambda: [topic_create(2, "News"), message(3, message="hello")],
    kind="forum",
    title="Forum chat",
)


def _check(scenario: Scenario) -> None:
    tried, found = sweep(scenario)

    assert tried > 20
    assert not found, found[0]


@pytest.mark.parametrize("scenario", [POSTS, ALBUM], ids=lambda s: s.name)
def test_a_failed_request_never_loses_or_repeats_a_post(scenario):
    _check(scenario)


@settings(max_examples=5, derandomize=True, deadline=None, database=None)
@given(clone_world.worlds())
def test_a_failed_request_never_loses_repeats_or_misplaces_a_comment(world):
    _check(world_scenario(world))


@pytest.mark.xfail(strict=True, reason="issue #532: the caption's rest is lost")
def test_a_failed_request_never_loses_the_rest_of_a_long_caption():
    _check(LONG_CAPTION)


@pytest.mark.xfail(strict=True, reason="issue #533: the topic blocks the clone")
def test_a_failed_request_never_blocks_a_forum_clone():
    _check(NEW_TOPIC)
