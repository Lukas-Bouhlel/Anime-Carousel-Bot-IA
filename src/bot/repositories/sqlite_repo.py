"""SQLite repository for slides, votes, and published carousels."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Final

from bot.models.slide import Category, Slide, VoteResult, VoteValue

_SCHEMA_SQL: Final[str] = """
CREATE TABLE IF NOT EXISTS slides (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    category     TEXT    NOT NULL,
    title        TEXT    NOT NULL,
    description  TEXT    NOT NULL,
    media_url    TEXT,
    action_url   TEXT,
    action_label TEXT,
    position     INTEGER NOT NULL DEFAULT 0,
    is_active    INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    scheduled_at TEXT,
    created_at   TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_slides_category_pos
    ON slides (category, is_active, position, id);

CREATE TABLE IF NOT EXISTS votes (
    slide_id   INTEGER NOT NULL,
    user_id    INTEGER NOT NULL,
    value      INTEGER NOT NULL CHECK (value IN (-1, 1)),
    updated_at TEXT    NOT NULL,
    PRIMARY KEY (slide_id, user_id),
    FOREIGN KEY (slide_id) REFERENCES slides(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS published_carousels (
    chat_id       INTEGER NOT NULL,
    message_id    INTEGER NOT NULL,
    category      TEXT,
    current_index INTEGER NOT NULL DEFAULT 0,
    updated_at    TEXT    NOT NULL,
    PRIMARY KEY (chat_id, message_id)
);
"""

_SLIDE_SELECT_WITH_VOTES: Final[str] = """
SELECT
    s.id,
    s.category,
    s.title,
    s.description,
    s.media_url,
    s.action_url,
    s.action_label,
    s.position,
    s.is_active,
    s.scheduled_at,
    s.created_at,
    COALESCE(SUM(CASE WHEN v.value = 1 THEN 1 ELSE 0 END), 0) AS likes,
    COALESCE(SUM(CASE WHEN v.value = -1 THEN 1 ELSE 0 END), 0) AS dislikes
FROM slides s
LEFT JOIN votes v ON v.slide_id = s.id
"""

_UPDATABLE_COLUMNS: Final[frozenset[str]] = frozenset(
    {
        "category",
        "title",
        "description",
        "media_url",
        "action_url",
        "action_label",
        "position",
        "is_active",
        "scheduled_at",
    }
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class SQLiteRepository:
    """Thread-safe parameterized SQLite persistence layer."""

    def __init__(self, db_path: str = ":memory:") -> None:
        self._db_path = db_path
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON;")

    def init_schema(self) -> None:
        """Create tables and indexes if they do not exist."""
        with self._conn:
            self._conn.executescript(_SCHEMA_SQL)

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        self._conn.close()

    @staticmethod
    def _row_to_slide(row: sqlite3.Row) -> Slide:
        return Slide(
            id=int(row["id"]),
            category=Category(str(row["category"])),
            title=str(row["title"]),
            description=str(row["description"]),
            media_url=str(row["media_url"]) if row["media_url"] is not None else None,
            action_url=str(row["action_url"]) if row["action_url"] is not None else None,
            action_label=str(row["action_label"]) if row["action_label"] is not None else None,
            likes=int(row["likes"]),
            dislikes=int(row["dislikes"]),
            position=int(row["position"]),
            is_active=bool(row["is_active"]),
            created_at=str(row["created_at"]),
            scheduled_at=str(row["scheduled_at"]) if row["scheduled_at"] is not None else None,
        )

    def create_slide(self, slide: Slide) -> Slide:
        """Insert a new slide and return it with its assigned ID."""
        created_at = slide.created_at or _utc_now_iso()
        with self._conn:
            cursor = self._conn.execute(
                """
                INSERT INTO slides (
                    category, title, description, media_url, action_url,
                    action_label, position, is_active, scheduled_at, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    slide.category.value,
                    slide.title,
                    slide.description,
                    slide.media_url,
                    slide.action_url,
                    slide.action_label,
                    slide.position,
                    int(slide.is_active),
                    slide.scheduled_at,
                    created_at,
                ),
            )
        slide_id = cursor.lastrowid
        assert slide_id is not None
        return Slide(
            id=int(slide_id),
            category=slide.category,
            title=slide.title,
            description=slide.description,
            media_url=slide.media_url,
            action_url=slide.action_url,
            action_label=slide.action_label,
            likes=0,
            dislikes=0,
            position=slide.position,
            is_active=slide.is_active,
            created_at=created_at,
            scheduled_at=slide.scheduled_at,
        )

    def get_slide(self, slide_id: int) -> Slide | None:
        """Fetch a single slide with aggregated vote counts."""
        row = self._conn.execute(
            f"{_SLIDE_SELECT_WITH_VOTES} WHERE s.id = ? GROUP BY s.id",
            (slide_id,),
        ).fetchone()
        return self._row_to_slide(row) if row is not None else None

    def list_slides(
        self,
        category: Category | None = None,
        *,
        active_only: bool = True,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[Slide]:
        """List slides ordered by position then ID, with optional category/pagination."""
        clauses: list[str] = []
        params: list[object] = []

        if category is not None:
            clauses.append("s.category = ?")
            params.append(category.value)
        if active_only:
            clauses.append("s.is_active = 1")

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"{_SLIDE_SELECT_WITH_VOTES} {where_sql} GROUP BY s.id ORDER BY s.position ASC, s.id ASC"

        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([limit, offset])
        elif offset > 0:
            sql += " LIMIT -1 OFFSET ?"
            params.append(offset)

        rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_slide(r) for r in rows]

    def count_slides(
        self,
        category: Category | None = None,
        *,
        active_only: bool = True,
    ) -> int:
        """Return total number of slides matching the filters."""
        clauses: list[str] = []
        params: list[object] = []
        if category is not None:
            clauses.append("category = ?")
            params.append(category.value)
        if active_only:
            clauses.append("is_active = 1")
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        row = self._conn.execute(f"SELECT COUNT(*) AS cnt FROM slides {where_sql}", params).fetchone()
        return int(row["cnt"]) if row is not None else 0

    def update_slide(self, slide_id: int, **fields: object) -> Slide | None:
        """Update selected allowlisted columns on a slide."""
        if not fields:
            return self.get_slide(slide_id)

        unknown = set(fields) - _UPDATABLE_COLUMNS
        if unknown:
            raise ValueError(f"Unsupported slide fields for update: {sorted(unknown)}")

        assignments: list[str] = []
        params: list[object] = []
        for col, val in fields.items():
            if col == "category" and isinstance(val, Category):
                val = val.value
            elif col == "is_active" and isinstance(val, bool):
                val = int(val)
            assignments.append(f"{col} = ?")
            params.append(val)
        params.append(slide_id)

        with self._conn:
            cursor = self._conn.execute(
                f"UPDATE slides SET {', '.join(assignments)} WHERE id = ?",
                params,
            )
        if cursor.rowcount == 0:
            return None
        return self.get_slide(slide_id)

    def delete_slide(self, slide_id: int) -> bool:
        """Delete a slide by ID (cascades votes). Returns True if deleted."""
        with self._conn:
            cursor = self._conn.execute("DELETE FROM slides WHERE id = ?", (slide_id,))
        return cursor.rowcount > 0

    def delete_slides_by_category(self, category: Category) -> int:
        """Delete all slides belonging to a category (cascades votes)."""
        with self._conn:
            cursor = self._conn.execute(
                "DELETE FROM slides WHERE category = ?",
                (category.value,),
            )
        return int(cursor.rowcount)

    def get_user_vote(self, slide_id: int, user_id: int) -> int:
        """Return the user's current vote (1, -1, or 0 if none)."""
        row = self._conn.execute(
            "SELECT value FROM votes WHERE slide_id = ? AND user_id = ?",
            (slide_id, user_id),
        ).fetchone()
        return int(row["value"]) if row is not None else 0

    def record_vote(self, slide_id: int, user_id: int, value: VoteValue) -> VoteResult:
        """Insert, switch, or toggle off a user's vote atomically."""
        now = _utc_now_iso()
        with self._conn:
            existing = self._conn.execute(
                "SELECT value FROM votes WHERE slide_id = ? AND user_id = ?",
                (slide_id, user_id),
            ).fetchone()

            if existing is not None and int(existing["value"]) == int(value):
                self._conn.execute(
                    "DELETE FROM votes WHERE slide_id = ? AND user_id = ?",
                    (slide_id, user_id),
                )
                user_vote = 0
                changed = True
            elif existing is not None:
                self._conn.execute(
                    "UPDATE votes SET value = ?, updated_at = ? WHERE slide_id = ? AND user_id = ?",
                    (int(value), now, slide_id, user_id),
                )
                user_vote = int(value)
                changed = True
            else:
                self._conn.execute(
                    "INSERT INTO votes (slide_id, user_id, value, updated_at) VALUES (?, ?, ?, ?)",
                    (slide_id, user_id, int(value), now),
                )
                user_vote = int(value)
                changed = True

            counts = self._conn.execute(
                """
                SELECT
                    COALESCE(SUM(CASE WHEN value = 1 THEN 1 ELSE 0 END), 0) AS likes,
                    COALESCE(SUM(CASE WHEN value = -1 THEN 1 ELSE 0 END), 0) AS dislikes
                FROM votes
                WHERE slide_id = ?
                """,
                (slide_id,),
            ).fetchone()

        return VoteResult(
            slide_id=slide_id,
            likes=int(counts["likes"]),
            dislikes=int(counts["dislikes"]),
            user_vote=user_vote,
            changed=changed,
        )

    def get_due_slides(self, now_iso: str) -> list[Slide]:
        """Return active slides scheduled at or before `now_iso`."""
        rows = self._conn.execute(
            f"""
            {_SLIDE_SELECT_WITH_VOTES}
            WHERE s.is_active = 1
              AND s.scheduled_at IS NOT NULL
              AND s.scheduled_at <= ?
            GROUP BY s.id
            ORDER BY s.scheduled_at ASC, s.id ASC
            """,
            (now_iso,),
        ).fetchall()
        return [self._row_to_slide(r) for r in rows]

    def clear_schedule(self, slide_id: int) -> None:
        """Clear `scheduled_at` once a slide has been published by the scheduler."""
        with self._conn:
            self._conn.execute("UPDATE slides SET scheduled_at = NULL WHERE id = ?", (slide_id,))

    def save_published_carousel(
        self,
        chat_id: int,
        message_id: int,
        category: Category | None,
        current_index: int,
    ) -> None:
        """Upsert a tracked carousel message for scheduled refreshes."""
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO published_carousels (chat_id, message_id, category, current_index, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(chat_id, message_id) DO UPDATE SET
                    category = excluded.category,
                    current_index = excluded.current_index,
                    updated_at = excluded.updated_at
                """,
                (
                    chat_id,
                    message_id,
                    category.value if category is not None else None,
                    current_index,
                    _utc_now_iso(),
                ),
            )

    def list_published_carousels(self) -> list[tuple[int, int, Category | None, int]]:
        """Return all tracked (chat_id, message_id, category, current_index) tuples."""
        rows = self._conn.execute(
            "SELECT chat_id, message_id, category, current_index FROM published_carousels"
        ).fetchall()
        result: list[tuple[int, int, Category | None, int]] = []
        for row in rows:
            raw_cat = row["category"]
            cat = Category(str(raw_cat)) if raw_cat is not None else None
            result.append((int(row["chat_id"]), int(row["message_id"]), cat, int(row["current_index"])))
        return result

    def delete_published_carousel(self, chat_id: int, message_id: int) -> None:
        """Remove a tracked carousel message (e.g. if deleted in Telegram)."""
        with self._conn:
            self._conn.execute(
                "DELETE FROM published_carousels WHERE chat_id = ? AND message_id = ?",
                (chat_id, message_id),
            )
