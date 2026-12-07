"""SQLite 元数据仓储。

保存四类事实：
- video_keys：每个单键的点播指针与状态（ONLINE/OFFLINE/UNPUBLISHED）；
- versions：每次同名上传产生的 MinIO 版本及其上传时登记的 SHA-256；
- receipts：本次下架回执（绑定下架时在线版本）；
- recovery_records / audit_events：恢复尝试与关键动作审计。

每个方法使用独立短连接；写事务显式 ``BEGIN IMMEDIATE``，
让“冲突判定 + 指针切换”在同一写事务内可线性化。
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Iterable

from .util import now_iso

SCHEMA = """
CREATE TABLE IF NOT EXISTS video_keys (
    key                  TEXT PRIMARY KEY,
    title                TEXT,
    status               TEXT NOT NULL CHECK (status IN ('ONLINE','OFFLINE','UNPUBLISHED')),
    current_version_id   TEXT,
    published_by         TEXT NOT NULL DEFAULT 'upload',
    source_receipt_id    TEXT,
    active_receipt_id    TEXT,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS versions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    key           TEXT NOT NULL,
    version_id    TEXT NOT NULL,
    sha256        TEXT NOT NULL,
    size          INTEGER NOT NULL,
    content_type  TEXT,
    filename      TEXT,
    created_at    TEXT NOT NULL,
    UNIQUE(key, version_id)
);
CREATE INDEX IF NOT EXISTS idx_versions_key ON versions(key, id);

CREATE TABLE IF NOT EXISTS receipts (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    receipt_id              TEXT NOT NULL UNIQUE,
    key                     TEXT NOT NULL,
    takedown_version_id     TEXT NOT NULL,
    takedown_sha256          TEXT NOT NULL,
    reason                  TEXT,
    operator                TEXT,
    created_at              TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_receipts_key ON receipts(key, id);

CREATE TABLE IF NOT EXISTS recovery_records (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    receipt_id         TEXT,
    key                TEXT NOT NULL,
    target_version_id  TEXT NOT NULL,
    result             TEXT NOT NULL,
    detail             TEXT,
    operator           TEXT,
    created_at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_recovery_key ON recovery_records(key, id);

CREATE TABLE IF NOT EXISTS audit_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT NOT NULL,
    key         TEXT,
    action      TEXT NOT NULL,
    actor       TEXT,
    detail      TEXT
);
CREATE INDEX IF NOT EXISTS idx_audit_key ON audit_events(key, id);
"""


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


class Repository:
    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(SCHEMA)
            conn.execute("PRAGMA journal_mode=WAL")

    # ---------------------------------------------------------------- keys
    def get_key(self, key: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            return _row_to_dict(
                conn.execute("SELECT * FROM video_keys WHERE key = ?", (key,)).fetchone()
            )

    def list_keys(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT k.*, v.sha256 AS current_sha256, v.size AS current_size,
                       v.filename AS current_filename, v.created_at AS current_created_at
                FROM video_keys k
                LEFT JOIN versions v
                  ON v.key = k.key AND v.version_id = k.current_version_id
                ORDER BY k.updated_at DESC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    # ------------------------------------------------------------- versions
    def insert_version(
        self,
        *,
        key: str,
        version_id: str,
        sha256: str,
        size: int,
        content_type: str | None,
        filename: str | None,
        ts: str | None = None,
    ) -> None:
        ts = ts or now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO versions(key, version_id, sha256, size, content_type, filename, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (key, version_id, sha256, size, content_type, filename, ts),
            )

    def get_version(self, key: str, version_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            return _row_to_dict(
                conn.execute(
                    "SELECT * FROM versions WHERE key = ? AND version_id = ?",
                    (key, version_id),
                ).fetchone()
            )

    def list_versions(self, key: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM versions WHERE key = ? ORDER BY id ASC", (key,)
            ).fetchall()
            return [dict(r) for r in rows]

    # ------------------------------------------------------------ receipts
    def insert_receipt(
        self,
        *,
        receipt_id: str,
        key: str,
        takedown_version_id: str,
        takedown_sha256: str,
        reason: str | None,
        operator: str | None,
        ts: str,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO receipts(receipt_id, key, takedown_version_id, takedown_sha256,
                                     reason, operator, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    receipt_id,
                    key,
                    takedown_version_id,
                    takedown_sha256,
                    reason,
                    operator,
                    ts,
                ),
            )

    def get_receipt(self, receipt_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            return _row_to_dict(
                conn.execute(
                    "SELECT * FROM receipts WHERE receipt_id = ?", (receipt_id,)
                ).fetchone()
            )

    def list_receipts(self, key: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM receipts WHERE key = ? ORDER BY id DESC", (key,)
            ).fetchall()
            return [dict(r) for r in rows]

    # ------------------------------------------------------- recovery logs
    def record_recovery(
        self,
        *,
        receipt_id: str | None,
        key: str,
        target_version_id: str,
        result: str,
        detail: dict[str, Any] | None = None,
        operator: str | None = None,
        ts: str | None = None,
    ) -> int:
        ts = ts or now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO recovery_records(receipt_id, key, target_version_id, result,
                                             detail, operator, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    receipt_id,
                    key,
                    target_version_id,
                    result,
                    json.dumps(detail, ensure_ascii=False) if detail is not None else None,
                    operator,
                    ts,
                ),
            )
            return int(cur.lastrowid)

    def list_recovery_records(self, key: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        sql = "SELECT * FROM recovery_records"
        params: list[Any] = []
        if key:
            sql += " WHERE key = ?"
            params.append(key)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                if d.get("detail"):
                    try:
                        d["detail"] = json.loads(d["detail"])
                    except json.JSONDecodeError:
                        pass
                out.append(d)
            return out

    # -------------------------------------------------------------- audit
    def add_audit(
        self,
        *,
        action: str,
        key: str | None = None,
        actor: str | None = None,
        detail: dict[str, Any] | None = None,
        ts: str | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> None:
        ts = ts or now_iso()
        payload = json.dumps(detail, ensure_ascii=False) if detail is not None else None
        if conn is not None:
            conn.execute(
                "INSERT INTO audit_events(ts, key, action, actor, detail) VALUES (?, ?, ?, ?, ?)",
                (ts, key, action, actor, payload),
            )
            return
        with self._connect() as own:
            own.execute(
                "INSERT INTO audit_events(ts, key, action, actor, detail) VALUES (?, ?, ?, ?, ?)",
                (ts, key, action, actor, payload),
            )

    def list_audit(self, key: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        sql = "SELECT * FROM audit_events"
        params: list[Any] = []
        if key:
            sql += " WHERE key = ?"
            params.append(key)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        with self._connect() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    # ------------------------------------------------- atomic transitions
    def commit_upload(
        self,
        *,
        key: str,
        title: str | None,
        version_id: str,
        sha256: str,
        size: int,
        content_type: str | None,
        filename: str | None,
        publish: bool,
        operator: str | None,
        ts: str,
    ) -> dict[str, Any]:
        """登记版本摘要；publish=True 时同时把点播指针切到新版本。"""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    INSERT INTO versions(key, version_id, sha256, size, content_type, filename, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (key, version_id, sha256, size, content_type, filename, ts),
                )
                if publish:
                    conn.execute(
                        """
                        INSERT INTO video_keys(key, title, status, current_version_id,
                                               published_by, source_receipt_id,
                                               active_receipt_id, created_at, updated_at)
                        VALUES (?, ?, 'ONLINE', ?, 'upload', NULL, NULL, ?, ?)
                        ON CONFLICT(key) DO UPDATE SET
                            title = COALESCE(excluded.title, video_keys.title),
                            status = 'ONLINE',
                            current_version_id = excluded.current_version_id,
                            published_by = 'upload',
                            source_receipt_id = NULL,
                            active_receipt_id = NULL,
                            updated_at = excluded.updated_at
                        """,
                        (key, title, version_id, ts, ts),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO video_keys(key, title, status, current_version_id,
                                               published_by, source_receipt_id,
                                               active_receipt_id, created_at, updated_at)
                        VALUES (?, ?, 'UNPUBLISHED', NULL, 'upload', NULL, NULL, ?, ?)
                        ON CONFLICT(key) DO UPDATE SET
                            title = COALESCE(excluded.title, video_keys.title),
                            updated_at = excluded.updated_at
                        """,
                        (key, title, ts, ts),
                    )
                self._audit_conn(
                    conn, ts, key, "UPLOAD", operator,
                    {"version_id": version_id, "sha256": sha256, "size": size,
                     "content_type": content_type, "filename": filename, "published": publish},
                )
                if publish:
                    self._audit_conn(
                        conn, ts, key, "PUBLISH", operator,
                        {"version_id": version_id, "published_by": "upload"},
                    )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        result = self.get_key(key)
        assert result is not None
        return result

    def commit_takedown(
        self,
        *,
        key: str,
        receipt_id: str,
        takedown_version_id: str,
        takedown_sha256: str,
        reason: str | None,
        operator: str | None,
        ts: str,
    ) -> dict[str, Any]:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    INSERT INTO receipts(receipt_id, key, takedown_version_id, takedown_sha256,
                                         reason, operator, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (receipt_id, key, takedown_version_id, takedown_sha256, reason, operator, ts),
                )
                conn.execute(
                    """
                    UPDATE video_keys
                       SET status = 'OFFLINE',
                           active_receipt_id = ?,
                           updated_at = ?
                     WHERE key = ?
                    """,
                    (receipt_id, ts, key),
                )
                self._audit_conn(
                    conn, ts, key, "TAKEDOWN", operator,
                    {"receipt_id": receipt_id, "takedown_version_id": takedown_version_id,
                     "reason": reason},
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        result = self.get_key(key)
        assert result is not None
        return result

    def apply_recovery(
        self,
        *,
        key: str,
        receipt_id: str,
        target_version_id: str,
        operator: str | None,
        ts: str,
    ) -> dict[str, Any]:
        """验证通过后的原子提交。

        在写事务内重新读取键状态并复算冲突闸门，封堵
        “校验期间同名新录像抢先发布”的 TOCTOU 窗口。
        返回 ``{"outcome": "RESTORED"}`` 或
        ``{"outcome": "CONFLICT", "key": <最新键状态>}``。
        """
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                ks_row = conn.execute(
                    "SELECT * FROM video_keys WHERE key = ?", (key,)
                ).fetchone()
                if ks_row is None:
                    conn.execute("ROLLBACK")
                    return {"outcome": "CONFLICT", "key": None}
                ks = dict(ks_row)

                can_restore = (
                    (ks["status"] == "OFFLINE" and ks["active_receipt_id"] == receipt_id)
                    or (
                        ks["status"] == "ONLINE"
                        and ks["published_by"] == "recovery"
                        and ks["source_receipt_id"] == receipt_id
                        and ks["current_version_id"] == target_version_id
                    )
                )
                if not can_restore:
                    conn.execute("COMMIT")  # 只读判定，释放写锁
                    return {"outcome": "CONFLICT", "key": ks}

                conn.execute(
                    """
                    UPDATE video_keys
                       SET status = 'ONLINE',
                           current_version_id = ?,
                           published_by = 'recovery',
                           source_receipt_id = ?,
                           active_receipt_id = NULL,
                           updated_at = ?
                     WHERE key = ?
                    """,
                    (target_version_id, receipt_id, ts, key),
                )
                cur = conn.execute(
                    """
                    INSERT INTO recovery_records(receipt_id, key, target_version_id, result,
                                                 detail, operator, created_at)
                    VALUES (?, ?, ?, 'RESTORED', ?, ?, ?)
                    """,
                    (
                        receipt_id,
                        key,
                        target_version_id,
                        json.dumps({"verified_sha256": True}, ensure_ascii=False),
                        operator,
                        ts,
                    ),
                )
                record_id = int(cur.lastrowid)
                self._audit_conn(
                    conn, ts, key, "RECOVER", operator,
                    {"receipt_id": receipt_id, "target_version_id": target_version_id,
                     "recovery_record_id": record_id},
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return {"outcome": "RESTORED", "key": self.get_key(key)}

    def commit_publish(
        self,
        *,
        key: str,
        version_id: str,
        operator: str | None,
        ts: str,
    ) -> dict[str, Any] | None:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                ver = conn.execute(
                    "SELECT * FROM versions WHERE key = ? AND version_id = ?",
                    (key, version_id),
                ).fetchone()
                if ver is None:
                    conn.execute("ROLLBACK")
                    return None
                conn.execute(
                    """
                    INSERT INTO video_keys(key, title, status, current_version_id,
                                           published_by, source_receipt_id,
                                           active_receipt_id, created_at, updated_at)
                    VALUES (?, NULL, 'ONLINE', ?, 'publish', NULL, NULL, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        status = 'ONLINE',
                        current_version_id = excluded.current_version_id,
                        published_by = 'publish',
                        source_receipt_id = NULL,
                        active_receipt_id = NULL,
                        updated_at = excluded.updated_at
                    """,
                    (key, version_id, ts, ts),
                )
                self._audit_conn(
                    conn, ts, key, "PUBLISH", operator,
                    {"version_id": version_id, "published_by": "publish"},
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return self.get_key(key)

    @staticmethod
    def _audit_conn(
        conn: sqlite3.Connection,
        ts: str,
        key: str | None,
        action: str,
        actor: str | None,
        detail: dict[str, Any] | None,
    ) -> None:
        conn.execute(
            "INSERT INTO audit_events(ts, key, action, actor, detail) VALUES (?, ?, ?, ?, ?)",
            (ts, key, action, actor,
             json.dumps(detail, ensure_ascii=False) if detail is not None else None),
        )

    def all_audit(self) -> list[dict[str, Any]]:
        return self.list_audit(limit=200)
