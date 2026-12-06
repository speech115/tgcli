"""One source->destination leg of a clone: posts, or the discussion group."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import ClassVar, Literal

from tgcli.clone import state
from tgcli.clone.ids import DestCommentId, DestPostId, SourceCommentId, SourcePostId

WINDOW = 100

LegKind = Literal["posts", "discussion"]


@dataclass
class Leg[S: (SourcePostId, SourceCommentId), D: (DestPostId, DestCommentId)](ABC):
    """The view of CloneState that batching/transport/replies read. Cursor and
    id-map writes land on the underlying CloneState; callers still save the
    CloneState itself. A leg knows its kind and its other leg, so code that
    crosses legs asks ``leg.other`` instead of naming CloneState fields."""

    clone_state: state.CloneState
    kind: ClassVar[LegKind]

    @property
    @abstractmethod
    def source_kind(self) -> str: ...

    @property
    @abstractmethod
    def destination_kind(self) -> str: ...

    @property
    @abstractmethod
    def source_peer_id(self) -> int | None: ...

    @property
    @abstractmethod
    def other(self) -> AnyLeg: ...

    @abstractmethod
    def source_id(self, raw: int) -> S:
        """Brand a raw id read off this leg's source as this leg's id."""

    @abstractmethod
    def dest_for(self, source_id: S) -> D | None: ...

    def dest_for_raw(self, raw: int) -> D | None:
        """The destination of a raw id that names a message in this leg's source."""
        return self.dest_for(self.source_id(raw))

    @abstractmethod
    def record_mapping(self, source_id: S, destination_id: D) -> None: ...

    @abstractmethod
    def destination_id(self, raw: int) -> D:
        """Brand a raw id Telegram returned for this leg's destination."""

    @abstractmethod
    def record_caption_rest(self, source_id: S, destination_id: D) -> None:
        """Record the message that carries the rest of a split caption."""

    @abstractmethod
    def record_edit(self, source_id: S, destination_id: D, edit_ts: int) -> None:
        """Record an edit-history reply message and its applied edit timestamp."""

    @abstractmethod
    def record_edit_date(self, source_id: S, edit_ts: int) -> None:
        """Record an applied in-place mutation timestamp without a new message."""

    @abstractmethod
    def last_edit_date(self, source_id: S) -> int:
        """Return the last applied edit unix timestamp for ``source_id``, or 0."""

    def record_raw_edit(self, source_raw: int, dest_raw: int, edit_ts: int) -> None:
        self.record_edit(
            self.source_id(source_raw), self.destination_id(dest_raw), edit_ts
        )

    def record_raw_edit_date(self, source_raw: int, edit_ts: int) -> None:
        self.record_edit_date(self.source_id(source_raw), edit_ts)

    def last_raw_edit_date(self, source_raw: int) -> int:
        return self.last_edit_date(self.source_id(source_raw))

    def record_raw_caption_rest(self, source_raw: int, destination_raw: int) -> None:
        self.record_caption_rest(
            self.source_id(source_raw), self.destination_id(destination_raw)
        )

    def record_raw_mapping(self, source_raw: int, destination_raw: int) -> None:
        """Record a send whose ids came back from Telegram as plain ints."""
        self.record_mapping(
            self.source_id(source_raw), self.destination_id(destination_raw)
        )

    @property
    @abstractmethod
    def cursor(self) -> int: ...

    @cursor.setter
    @abstractmethod
    def cursor(self, value: int) -> None: ...


@dataclass
class PostsLeg(Leg[SourcePostId, DestPostId]):
    kind: ClassVar[LegKind] = "posts"

    @property
    def source_kind(self) -> str:
        return self.clone_state.source_kind

    @property
    def destination_kind(self) -> str:
        return self.clone_state.destination_kind

    @property
    def source_peer_id(self) -> int | None:
        return self.clone_state.source_peer_id

    @property
    def other(self) -> DiscussionLeg:
        return DiscussionLeg(self.clone_state)

    def source_id(self, raw: int) -> SourcePostId:
        return SourcePostId(raw)

    def destination_id(self, raw: int) -> DestPostId:
        return DestPostId(raw)

    def dest_for(self, source_id: SourcePostId) -> DestPostId | None:
        return self.clone_state.dest_for(source_id)

    def record_mapping(
        self, source_id: SourcePostId, destination_id: DestPostId
    ) -> None:
        self.clone_state.record_mapping(source_id, destination_id)

    def record_caption_rest(
        self, source_id: SourcePostId, destination_id: DestPostId
    ) -> None:
        self.clone_state.record_caption_rest(source_id, destination_id)

    def record_edit(
        self, source_id: SourcePostId, destination_id: DestPostId, edit_ts: int
    ) -> None:
        self.clone_state.record_edit(source_id, destination_id, edit_ts)

    def record_edit_date(self, source_id: SourcePostId, edit_ts: int) -> None:
        self.clone_state.record_edit_date(source_id, edit_ts)

    def last_edit_date(self, source_id: SourcePostId) -> int:
        return self.clone_state.edit_dates.get(source_id, 0)

    @property
    def cursor(self) -> int:
        return self.clone_state.cursor

    @cursor.setter
    def cursor(self, value: int) -> None:
        self.clone_state.cursor = value


@dataclass
class DiscussionLeg(Leg[SourceCommentId, DestCommentId]):
    kind: ClassVar[LegKind] = "discussion"

    @property
    def source_kind(self) -> str:
        return "megagroup"

    @property
    def destination_kind(self) -> str:
        return "megagroup"

    @property
    def source_peer_id(self) -> int | None:
        return self.clone_state.discussion_source_peer_id

    @property
    def other(self) -> PostsLeg:
        return PostsLeg(self.clone_state)

    def source_id(self, raw: int) -> SourceCommentId:
        return SourceCommentId(raw)

    def destination_id(self, raw: int) -> DestCommentId:
        return DestCommentId(raw)

    def dest_for(self, source_id: SourceCommentId) -> DestCommentId | None:
        return self.clone_state.discussion_dest_for(source_id)

    def record_mapping(
        self, source_id: SourceCommentId, destination_id: DestCommentId
    ) -> None:
        self.clone_state.record_discussion_mapping(source_id, destination_id)

    def record_caption_rest(
        self, source_id: SourceCommentId, destination_id: DestCommentId
    ) -> None:
        self.clone_state.record_discussion_caption_rest(source_id, destination_id)

    def record_edit(
        self, source_id: SourceCommentId, destination_id: DestCommentId, edit_ts: int
    ) -> None:
        self.clone_state.record_discussion_edit(source_id, destination_id, edit_ts)

    def record_edit_date(self, source_id: SourceCommentId, edit_ts: int) -> None:
        self.clone_state.record_discussion_edit_date(source_id, edit_ts)

    def last_edit_date(self, source_id: SourceCommentId) -> int:
        return self.clone_state.discussion_edit_dates.get(source_id, 0)

    @property
    def cursor(self) -> int:
        return self.clone_state.discussion_cursor

    @cursor.setter
    def cursor(self, value: int) -> None:
        self.clone_state.discussion_cursor = value


type AnyLeg = PostsLeg | DiscussionLeg


def posts(clone_state: state.CloneState) -> PostsLeg:
    return PostsLeg(clone_state)


def discussion(clone_state: state.CloneState) -> DiscussionLeg:
    return DiscussionLeg(clone_state)
