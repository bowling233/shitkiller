from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_MIME_TO_EXT = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
}


def save_media(data_dir: Path, data: bytes, mime_type: str) -> str:
    """Persist image bytes under data_dir/media/<sha256><ext> atomically and return the relative path."""
    digest = hashlib.sha256(data).hexdigest()
    ext = _MIME_TO_EXT.get(mime_type.lower().strip(), ".img")
    media_dir = data_dir / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    rel_path = f"media/{digest}{ext}"
    dest = data_dir / rel_path
    if dest.is_file():
        return rel_path

    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", dir=str(media_dir))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fp:
            fp.write(data)
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, dest)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return rel_path


def prune_unreferenced_media(
    data_dir: Path,
    referenced: set[str],
    min_age_seconds: float = 300.0,
) -> int:
    """Delete unreferenced files in data_dir/media older than min_age_seconds."""
    media_dir = data_dir / "media"
    if not media_dir.is_dir():
        return 0
    cutoff = time.time() - min_age_seconds
    removed = 0
    for entry in media_dir.iterdir():
        if not entry.is_file() or entry.name.startswith(".tmp-"):
            continue
        rel_path = f"media/{entry.name}"
        if rel_path in referenced:
            continue
        try:
            if entry.stat().st_mtime < cutoff:
                entry.unlink(missing_ok=True)
                removed += 1
        except OSError:
            pass
    return removed


@dataclass(frozen=True)
class CachedGroupMessage:
    group_openid: str
    msg_id: str
    msg_idx: str = ""
    author_openid: str = ""
    author_name: str = ""
    content: str = ""
    attachments: list[dict[str, Any]] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)


class Store:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(db_path))
        self._conn.row_factory = sqlite3.Row
        try:
            os.chmod(db_path, 0o600)
        except OSError:
            pass
        self._init_schema()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            PRAGMA journal_mode=WAL;

            CREATE TABLE IF NOT EXISTS group_messages (
                group_openid TEXT NOT NULL,
                msg_id TEXT NOT NULL,
                msg_idx TEXT NOT NULL DEFAULT '',
                author_openid TEXT NOT NULL DEFAULT '',
                author_name TEXT NOT NULL DEFAULT '',
                content TEXT NOT NULL DEFAULT '',
                attachments_json TEXT NOT NULL DEFAULT '[]',
                created_at REAL NOT NULL,
                PRIMARY KEY (group_openid, msg_id)
            );

            CREATE INDEX IF NOT EXISTS idx_group_messages_ref
                ON group_messages (group_openid, msg_idx);

            CREATE INDEX IF NOT EXISTS idx_group_messages_ts
                ON group_messages (group_openid, created_at);

            CREATE TABLE IF NOT EXISTS verdict_cache (
                cache_key TEXT PRIMARY KEY,
                reply_text TEXT NOT NULL,
                created_at REAL NOT NULL
            );
            """
        )
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def save_group_message(self, msg: CachedGroupMessage) -> None:
        attachments_json = json.dumps(msg.attachments, ensure_ascii=False)
        self._conn.execute(
            """
            INSERT INTO group_messages (
                group_openid, msg_id, msg_idx, author_openid, author_name,
                content, attachments_json, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(group_openid, msg_id) DO UPDATE SET
                msg_idx = CASE WHEN excluded.msg_idx != '' THEN excluded.msg_idx ELSE group_messages.msg_idx END,
                author_name = CASE WHEN excluded.author_name != '' THEN excluded.author_name ELSE group_messages.author_name END,
                content = excluded.content,
                attachments_json = excluded.attachments_json
            """,
            (
                msg.group_openid,
                msg.msg_id,
                msg.msg_idx,
                msg.author_openid,
                msg.author_name,
                msg.content,
                attachments_json,
                msg.created_at,
            ),
        )
        self._conn.commit()

    def update_group_message_attachments(
        self,
        group_openid: str,
        msg_id: str,
        attachments: list[dict[str, Any]],
    ) -> None:
        attachments_json = json.dumps(attachments, ensure_ascii=False)
        self._conn.execute(
            "UPDATE group_messages SET attachments_json = ? WHERE group_openid = ? AND msg_id = ?",
            (attachments_json, group_openid, msg_id),
        )
        self._conn.commit()

    def referenced_media_paths(self) -> set[str]:
        referenced: set[str] = set()
        rows = self._conn.execute(
            "SELECT attachments_json FROM group_messages WHERE attachments_json != '[]'"
        ).fetchall()
        for row in rows:
            try:
                items = json.loads(row["attachments_json"])
            except json.JSONDecodeError:
                continue
            if not isinstance(items, list):
                continue
            for item in items:
                if isinstance(item, dict):
                    local_path = item.get("local_path")
                    if isinstance(local_path, str) and local_path:
                        referenced.add(local_path)
        return referenced

    @staticmethod
    def _row_to_message(row: sqlite3.Row) -> CachedGroupMessage:
        try:
            attachments = json.loads(row["attachments_json"])
            if not isinstance(attachments, list):
                attachments = []
        except json.JSONDecodeError:
            attachments = []
        return CachedGroupMessage(
            group_openid=row["group_openid"],
            msg_id=row["msg_id"],
            msg_idx=row["msg_idx"],
            author_openid=row["author_openid"],
            author_name=row["author_name"],
            content=row["content"],
            attachments=attachments,
            created_at=row["created_at"],
        )

    def get_message_by_ref(self, group_openid: str, ref_msg_idx: str) -> CachedGroupMessage | None:
        if not ref_msg_idx:
            return None
        row = self._conn.execute(
            """
            SELECT * FROM group_messages
            WHERE group_openid = ? AND msg_idx = ?
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (group_openid, ref_msg_idx),
        ).fetchone()
        if row is None:
            row = self._conn.execute(
                """
                SELECT * FROM group_messages
                WHERE group_openid = ? AND msg_id = ?
                LIMIT 1
                """,
                (group_openid, ref_msg_idx),
            ).fetchone()
        return self._row_to_message(row) if row else None

    def get_recent_context(
        self,
        group_openid: str,
        before_ts: float,
        exclude_msg_id: str,
        limit: int = 4,
    ) -> list[CachedGroupMessage]:
        rows = self._conn.execute(
            """
            SELECT * FROM group_messages
            WHERE group_openid = ? AND created_at <= ? AND msg_id != ?
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (group_openid, before_ts, exclude_msg_id, limit),
        ).fetchall()
        return [self._row_to_message(row) for row in reversed(rows)]

    def get_latest_message(self, group_openid: str, exclude_msg_id: str) -> CachedGroupMessage | None:
        row = self._conn.execute(
            """
            SELECT * FROM group_messages
            WHERE group_openid = ? AND msg_id != ?
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (group_openid, exclude_msg_id),
        ).fetchone()
        return self._row_to_message(row) if row else None

    def get_cached_verdict(self, cache_key: str, ttl_seconds: int) -> str | None:
        row = self._conn.execute(
            "SELECT reply_text, created_at FROM verdict_cache WHERE cache_key = ?",
            (cache_key,),
        ).fetchone()
        if row is None:
            return None
        if time.time() - row["created_at"] > ttl_seconds:
            self._conn.execute("DELETE FROM verdict_cache WHERE cache_key = ?", (cache_key,))
            self._conn.commit()
            return None
        return row["reply_text"]

    def save_cached_verdict(self, cache_key: str, reply_text: str) -> None:
        self._conn.execute(
            """
            INSERT INTO verdict_cache (cache_key, reply_text, created_at)
            VALUES (?, ?, ?)
            ON CONFLICT(cache_key) DO UPDATE SET
                reply_text = excluded.reply_text,
                created_at = excluded.created_at
            """,
            (cache_key, reply_text, time.time()),
        )
        self._conn.commit()

    def prune(self, msg_ttl_hours: int, cache_ttl_seconds: int) -> tuple[int, int]:
        now = time.time()
        msg_cutoff = now - msg_ttl_hours * 3600
        cache_cutoff = now - cache_ttl_seconds
        cur_msg = self._conn.execute("DELETE FROM group_messages WHERE created_at < ?", (msg_cutoff,))
        cur_cache = self._conn.execute("DELETE FROM verdict_cache WHERE created_at < ?", (cache_cutoff,))
        self._conn.commit()
        return cur_msg.rowcount or 0, cur_cache.rowcount or 0

    def stats(self) -> dict[str, int]:
        msg_count = self._conn.execute("SELECT COUNT(*) FROM group_messages").fetchone()[0]
        cache_count = self._conn.execute("SELECT COUNT(*) FROM verdict_cache").fetchone()[0]
        return {"group_messages": msg_count, "verdict_cache": cache_count}
