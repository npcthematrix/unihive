"""提问历史落库 (SQLite)。

单独一个库文件, 不挤进 ``logs/cache.db``: 历史是纯增量日志, 和缓存
生命周期完全不同 —— 缓存可以整体删掉重建, 历史删了就是用户的记录没了。

写入用同步 sqlite3 + ``asyncio.to_thread``。数据量小 (一次提问一行),
没必要为它引一套异步 ORM; 每次开连接的成本在 WAL 下可以忽略。
"""
from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS ask_log (
    id          TEXT PRIMARY KEY,
    question    TEXT NOT NULL,
    answer_md   TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL,
    error       TEXT NOT NULL DEFAULT '',
    new_chat    INTEGER NOT NULL DEFAULT 1,
    elapsed_ms  INTEGER NOT NULL DEFAULT 0,
    created_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ask_log_created ON ask_log(created_at DESC);
"""

_COLUMNS = "id, question, answer_md, status, error, new_chat, elapsed_ms, created_at"


class LumiStore:
    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self._lock = threading.Lock()
        self._ready = False

    # -- 同步实现 (在线程里跑) -------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _ensure(self, conn: sqlite3.Connection) -> None:
        if self._ready:
            return
        conn.executescript(_SCHEMA)
        self._ready = True

    def _save_sync(self, row: dict[str, Any]) -> None:
        with self._lock:
            conn = self._connect()
            try:
                self._ensure(conn)
                conn.execute(
                    f"INSERT INTO ask_log ({_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(id) DO UPDATE SET "
                    "answer_md=excluded.answer_md, status=excluded.status, "
                    "error=excluded.error, elapsed_ms=excluded.elapsed_ms",
                    (
                        row["id"],
                        row["question"],
                        row.get("answer_md") or "",
                        row["status"],
                        row.get("error") or "",
                        1 if row.get("new_chat", True) else 0,
                        int(row.get("elapsed_ms") or 0),
                        float(row["created_at"]),
                    ),
                )
                conn.commit()
            finally:
                conn.close()

    def _history_sync(self, limit: int) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                self._ensure(conn)
                rows = conn.execute(
                    f"SELECT {_COLUMNS} FROM ask_log ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            finally:
                conn.close()
        return [
            {
                "id": r["id"],
                "question": r["question"],
                "answer_md": r["answer_md"],
                "status": r["status"],
                "error": r["error"],
                "new_chat": bool(r["new_chat"]),
                "elapsed_ms": r["elapsed_ms"],
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    # -- 异步包装 -------------------------------------------------------------

    async def save(self, row: dict[str, Any]) -> None:
        try:
            await asyncio.to_thread(self._save_sync, row)
        except Exception as exc:  # noqa: BLE001 - 落库失败不能吞掉回答
            logger.warning("lumi_broker: 写历史失败 (%s)", exc)

    async def history(self, limit: int = 20) -> list[dict[str, Any]]:
        try:
            return await asyncio.to_thread(self._history_sync, limit)
        except Exception as exc:  # noqa: BLE001
            logger.warning("lumi_broker: 读历史失败 (%s)", exc)
            return []
