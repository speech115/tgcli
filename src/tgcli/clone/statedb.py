"""Per-clone SQLite/WAL state backend.

Owns schema, open/close, one-transaction writes of a meta row plus pending
map changes, and integrity checks. ``clone.state`` keeps the public
``CloneState`` / ``load`` / ``save`` seam; this module is the file format
behind it.
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
from collections.abc import Generator, Iterable
from contextlib import contextmanager
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from tgcli.errors import PolicyError
from tgcli.state_paths import create_private, ensure_parent_dir, restrict_file

SCHEMA_VERSION = 6

META_FIELDS = (
    "version",
    "account_user_id",
    "source_peer_id",
    "source_title",
    "source_kind",
    "destination_kind",
    "destination_peer_id",
    "destination_title",
    "destination_username",
    "creation_marker",
    "cursor",
    "retry_not_before",
    "created_at",
    "last_synced_at",
    "discussion_source_peer_id",
    "discussion_destination_peer_id",
    "discussion_linked",
    "discussion_cursor",
    "comments",
    "pinned_dest_id",
    "pin_occupied",
    "send_intents",
    "source_pts",
    "discussion_pts",
)


class MapTable(StrEnum):
    """The ``(source, dest)`` tables; the value is the SQL table name."""

    ID_MAP = "id_map"
    DISCUSSION_ID_MAP = "discussion_id_map"
    TOPIC_MAP = "topic_map"
    AVATAR_PHOTO_IDS = "avatar_photo_ids"
    ANCHOR_MAP = "anchor_map"
    CAPTION_REST_MAP = "caption_rest_map"
    DISCUSSION_CAPTION_REST_MAP = "discussion_caption_rest_map"
    EDIT_MAP = "edit_map"
    DISCUSSION_EDIT_MAP = "discussion_edit_map"
    EDIT_DATES = "edit_dates"
    DISCUSSION_EDIT_DATES = "discussion_edit_dates"


Pending = tuple[MapTable, int, int | None]

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    version INTEGER NOT NULL,
    account_user_id INTEGER NOT NULL,
    source_peer_id INTEGER NOT NULL,
    source_title TEXT NOT NULL,
    source_kind TEXT NOT NULL,
    destination_kind TEXT NOT NULL,
    destination_peer_id INTEGER,
    destination_title TEXT,
    destination_username TEXT,
    creation_marker TEXT,
    cursor INTEGER NOT NULL,
    retry_not_before TEXT,
    created_at TEXT NOT NULL,
    last_synced_at TEXT,
    discussion_source_peer_id INTEGER,
    discussion_destination_peer_id INTEGER,
    discussion_linked INTEGER NOT NULL,
    discussion_cursor INTEGER NOT NULL,
    comments TEXT NOT NULL,
    pinned_dest_id INTEGER,
    pin_occupied INTEGER NOT NULL,
    send_intents TEXT,
    source_pts INTEGER,
    discussion_pts INTEGER
);
CREATE TABLE IF NOT EXISTS id_map (
    source INTEGER PRIMARY KEY,
    dest INTEGER NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS discussion_id_map (
    source INTEGER PRIMARY KEY,
    dest INTEGER NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS topic_map (
    source INTEGER PRIMARY KEY,
    dest INTEGER NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS avatar_photo_ids (
    source INTEGER PRIMARY KEY,
    dest INTEGER NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS anchor_map (
    source INTEGER PRIMARY KEY,
    dest INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS caption_rest_map (
    source INTEGER PRIMARY KEY,
    dest INTEGER NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS discussion_caption_rest_map (
    source INTEGER PRIMARY KEY,
    dest INTEGER NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS edit_map (
    source INTEGER PRIMARY KEY,
    dest INTEGER NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS discussion_edit_map (
    source INTEGER PRIMARY KEY,
    dest INTEGER NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS edit_dates (
    source INTEGER PRIMARY KEY,
    dest INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS discussion_edit_dates (
    source INTEGER PRIMARY KEY,
    dest INTEGER NOT NULL
);
"""

_MIGRATIONS: dict[int, tuple[str, ...]] = {
    2: (
        "ALTER TABLE meta ADD COLUMN destination_title TEXT",
        "ALTER TABLE meta ADD COLUMN destination_username TEXT",
    ),
    3: (
        "CREATE TABLE IF NOT EXISTS anchor_map "
        "(source INTEGER PRIMARY KEY, dest INTEGER NOT NULL)",
    ),
    4: (
        "CREATE TABLE IF NOT EXISTS caption_rest_map "
        "(source INTEGER PRIMARY KEY, dest INTEGER NOT NULL UNIQUE)",
        "CREATE TABLE IF NOT EXISTS discussion_caption_rest_map "
        "(source INTEGER PRIMARY KEY, dest INTEGER NOT NULL UNIQUE)",
    ),
    5: ("ALTER TABLE meta ADD COLUMN send_intents TEXT",),
    6: (
        "ALTER TABLE meta ADD COLUMN source_pts INTEGER",
        "ALTER TABLE meta ADD COLUMN discussion_pts INTEGER",
        "CREATE TABLE IF NOT EXISTS edit_map "
        "(source INTEGER PRIMARY KEY, dest INTEGER NOT NULL UNIQUE)",
        "CREATE TABLE IF NOT EXISTS discussion_edit_map "
        "(source INTEGER PRIMARY KEY, dest INTEGER NOT NULL UNIQUE)",
        "CREATE TABLE IF NOT EXISTS edit_dates "
        "(source INTEGER PRIMARY KEY, dest INTEGER NOT NULL)",
        "CREATE TABLE IF NOT EXISTS discussion_edit_dates "
        "(source INTEGER PRIMARY KEY, dest INTEGER NOT NULL)",
    ),
}


_writers: dict[Path, sqlite3.Connection | None] = {}


@contextmanager
def open_writer(db_path: Path) -> Generator[None]:
    """Keep one WAL writer connection open for ``db_path`` across saves.

    The connection opens lazily on the first :func:`persist` inside the block
    and closes on exit, avoiding repeated open/pragma/close churn on every
    cloned batch. Re-entrant blocks for the same path share the outer handle.
    """
    key = db_path.resolve()
    if key in _writers:
        yield
        return
    _writers[key] = None
    try:
        yield
    finally:
        conn = _writers.pop(key, None)
        if conn is not None:
            _restrict_sidecars(db_path)
            with contextlib.suppress(sqlite3.Error):
                conn.close()


def connect(
    path: Path, *, create: bool = False, verify_integrity: bool = True
) -> sqlite3.Connection:
    """Open a clone DB with its pragmas and schema.

    Only a writer (``create``) lays the schema into a new or still-empty
    file. A reader refuses a file without it: the slot holds no state, and a
    schema written into it would make it look like a healthy database.
    ``verify_integrity`` stays on for reads and probes; ``persist`` skips
    repeating a full B-tree scan on every write.
    """
    ensure_parent_dir(path)
    created = not path.exists()
    if not create:
        if created:
            raise PolicyError(f"clone state {path.name} is missing")
        if path.stat().st_size == 0:
            raise PolicyError(
                f"clone state {path.name} is empty; it holds no clone state"
            )
    else:
        create_private(path)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version == 0 and not create:
            raise sqlite3.DatabaseError("no clone state schema")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        if created or version == 0:
            conn.executescript(_SCHEMA_SQL)
            conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            conn.commit()
        elif version != SCHEMA_VERSION:
            _migrate(conn, version, path)
        if verify_integrity:
            _require_integrity(conn, path)
    except PolicyError:
        raise
    except sqlite3.Error as exc:
        conn.close()
        raise PolicyError(
            f"clone state {path.name} is corrupted; manual repair is required"
        ) from exc
    _restrict_sidecars(path)
    return conn


def _migrate(conn: sqlite3.Connection, version: int, path: Path) -> None:
    """Step ``version`` up to ``SCHEMA_VERSION`` in one transaction, or refuse.

    The caller still holds the connection on the way out: a migration that
    raises closes it, a migration that lands leaves it open for the read.
    """
    if version > SCHEMA_VERSION or any(
        target not in _MIGRATIONS for target in range(version + 1, SCHEMA_VERSION + 1)
    ):
        conn.close()
        raise PolicyError(
            f"clone state {path.name} has unsupported schema version "
            f"{version}; expected {SCHEMA_VERSION}"
        )
    with conn:
        for target in range(version + 1, SCHEMA_VERSION + 1):
            for statement in _MIGRATIONS[target]:
                conn.execute(statement)
            conn.execute(f"PRAGMA user_version={target}")


def integrity_report(conn: sqlite3.Connection) -> str:
    rows = conn.execute("PRAGMA integrity_check").fetchall()
    if len(rows) == 1 and rows[0][0] == "ok":
        return "ok"
    return "; ".join(str(row[0]) for row in rows)


def schema_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def _require_integrity(conn: sqlite3.Connection, path: Path) -> None:
    report = integrity_report(conn)
    if report != "ok":
        conn.close()
        raise PolicyError(
            f"clone state {path.name} failed integrity check ({report}); "
            "manual repair is required"
        )


def sidecar_paths(db_path: Path) -> tuple[Path, Path]:
    return Path(f"{db_path}-wal"), Path(f"{db_path}-shm")


def _restrict_sidecars(db_path: Path) -> None:
    """Force any existing -wal/-shm sidecars to 0600 (fail-open, like
    ``restrict_file`` itself). SQLite gives new sidecars the .db's mode, so
    this repairs only those left by a .db that was once loose. Leaving them
    unrestricted would leak clone state plaintext through the sidecars."""
    for sidecar in sidecar_paths(db_path):
        if sidecar.exists():
            restrict_file(sidecar)


def load_meta(db_path: Path) -> dict[str, Any]:
    """Read only the `meta` row without scanning mapping tables or B-trees."""
    conn = connect(db_path, verify_integrity=False)
    try:
        row = conn.execute("SELECT * FROM meta WHERE id = 1").fetchone()
        if row is None:
            raise PolicyError("clone state database has no meta row")
        return {name: row[name] for name in META_FIELDS}
    finally:
        conn.close()


def load(db_path: Path) -> tuple[dict[str, Any], dict[MapTable, dict[int, int]]]:
    """The meta row and every map table, read raw; ``clone.state`` validates."""
    conn = connect(db_path)
    try:
        row = conn.execute("SELECT * FROM meta WHERE id = 1").fetchone()
        if row is None:
            raise PolicyError("clone state database has no meta row")
        meta = {name: row[name] for name in META_FIELDS}
        maps = {
            table: {
                int(source): int(dest)
                for source, dest in conn.execute(f"SELECT source, dest FROM {table}")
            }
            for table in MapTable
        }
    finally:
        conn.close()
    return meta, maps


def persist(db_path: Path, meta: dict[str, Any], pending: Iterable[Pending]) -> None:
    """Upsert the meta row and apply ``pending`` in one transaction.

    An upsert never silently drops a prior mapping: ``INSERT OR REPLACE``
    resolves a UNIQUE(dest) collision by deleting the row that held that
    destination, so recording a duplicate destination for a new source would
    lose an existing source's mapping with no error. ``ON CONFLICT(source)``
    still allows a same-source update (``record_avatar`` re-recording a
    changed avatar id); a genuine UNIQUE(dest) violation raises and the
    transaction rolls back, so prior state survives.
    """
    columns = ", ".join(("id", *META_FIELDS))
    marks = ", ".join("?" for _ in range(len(META_FIELDS) + 1))
    key = db_path.resolve()
    held = key in _writers
    if held:
        conn = _writers[key]
        if conn is None:
            conn = connect(db_path, create=True, verify_integrity=False)
            _writers[key] = conn
    else:
        conn = connect(db_path, create=True, verify_integrity=False)
    try:
        with conn:
            conn.execute(
                f"INSERT OR REPLACE INTO meta ({columns}) VALUES ({marks})",
                [1, *(meta[name] for name in META_FIELDS)],
            )
            for table, source, dest in pending:
                if dest is None:
                    conn.execute(f"DELETE FROM {table} WHERE source = ?", (source,))
                    continue
                try:
                    conn.execute(
                        f"INSERT INTO {table}(source, dest) VALUES (?, ?) "
                        "ON CONFLICT(source) DO UPDATE SET dest = excluded.dest",
                        (source, dest),
                    )
                except sqlite3.IntegrityError as exc:
                    raise PolicyError(
                        f"clone state {table} entry would map a source to a "
                        "destination already used by another source; duplicate "
                        "destination is not allowed"
                    ) from exc
    finally:
        if not held:
            conn.close()
    if not held:
        restrict_file(db_path)
        _restrict_sidecars(db_path)


def probe_path(db_path: Path) -> dict[str, Any]:
    if not db_path.exists():
        return {"schema_version": None, "integrity": "missing"}
    try:
        conn = connect(db_path, verify_integrity=False)
    except PolicyError as exc:
        return {"schema_version": None, "integrity": str(exc)}
    try:
        return {
            "schema_version": schema_version(conn),
            "integrity": integrity_report(conn),
        }
    except sqlite3.DatabaseError as exc:
        return {"schema_version": None, "integrity": str(exc)}
    finally:
        conn.close()


def archive_paths(*paths: Path) -> list[Path]:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    archived: list[Path] = []
    for path in paths:
        if path.exists():
            target = path.with_name(f"{path.name}.superseded-{stamp}")
            os.replace(path, target)
            archived.append(target)
    return archived
