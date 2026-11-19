"""SQLite 存储层。

设计要点：
- WAL 模式 + busy_timeout：多读单写，写者排队而不是立即报 SQLITE_BUSY。
- 每个版本（region 不可变、parcels、well_attributions、meta 指针）在
  同一个事务里写入，COMMIT 之前对任何读者都不可见 —— 失败或进程被杀
  时 SQLite 自动回滚，不会留下"半版"。
- meta.current_revision 是唯一的版本指针；发布时用
  `UPDATE ... WHERE current_revision = :base` 做乐观并发控制，
  同一基版的并发修订只有一份能把这个 UPDATE 做成，其余 rowcount=0 → 409。
"""
from __future__ import annotations

import json
import os
import sqlite3

_DEFAULT_DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "app.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    id               INTEGER PRIMARY KEY CHECK (id = 1),
    current_revision INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS versions (
    revision     INTEGER PRIMARY KEY,
    created_at   TEXT NOT NULL,
    parcel_count INTEGER NOT NULL,
    well_count   INTEGER NOT NULL
);

-- 区域在首次提交后不可变，只存一份。
CREATE TABLE IF NOT EXISTS regions (
    id      INTEGER PRIMARY KEY CHECK (id = 1),
    geojson TEXT NOT NULL
);

-- 井的几何在首次提交后不可变，归属按版本重算。
CREATE TABLE IF NOT EXISTS wells (
    well_id TEXT PRIMARY KEY,
    geojson TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS parcels (
    revision  INTEGER NOT NULL REFERENCES versions(revision),
    parcel_id TEXT NOT NULL,
    geojson   TEXT NOT NULL,
    PRIMARY KEY (revision, parcel_id)
);

CREATE TABLE IF NOT EXISTS well_attributions (
    revision  INTEGER NOT NULL REFERENCES versions(revision),
    well_id   TEXT NOT NULL REFERENCES wells(well_id),
    status    TEXT NOT NULL CHECK (status IN ('assigned', 'pending', 'uncovered')),
    parcel_id TEXT,
    candidates TEXT NOT NULL DEFAULT '[]',
    PRIMARY KEY (revision, well_id)
);

-- 外业核定的宗地界线：按唯一编号登记的一条直线段 + 两侧宗地号。
-- 独立于版本，登记不改变当前修订号。
CREATE TABLE IF NOT EXISTS field_boundaries (
    boundary_id       TEXT PRIMARY KEY,
    start_xy          TEXT NOT NULL,
    end_xy            TEXT NOT NULL,
    left_parcel_id    TEXT NOT NULL,
    right_parcel_id   TEXT NOT NULL,
    registered_at     TEXT NOT NULL,
    registered_revision INTEGER NOT NULL
);

-- 待修清单（物化）：登记成功或改图发布时整表重算，查询直接读这里。
-- 只保存尚未与两侧宗地共边吻合的线段；完全吻合的界线不在此表中。
CREATE TABLE IF NOT EXISTS boundary_backlog (
    boundary_id      TEXT PRIMARY KEY REFERENCES field_boundaries(boundary_id),
    revision         INTEGER NOT NULL,
    left_parcel_id   TEXT NOT NULL,
    right_parcel_id  TEXT NOT NULL,
    start_xy         TEXT NOT NULL,
    end_xy           TEXT NOT NULL,
    segments         TEXT NOT NULL DEFAULT '[]',
    unmatched_length REAL NOT NULL DEFAULT 0,
    total_length     REAL NOT NULL DEFAULT 0
);
"""


def db_path() -> str:
    """每次连接时读取环境变量，便于测试切换数据库文件。"""
    return os.environ.get("DB_PATH", _DEFAULT_DB)


def connect() -> sqlite3.Connection:
    path = db_path()
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    # isolation_level=None → 自动提交，事务用显式 BEGIN/COMMIT 控制。
    conn = sqlite3.connect(path, timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def _ensure_columns(conn: sqlite3.Connection) -> None:
    """轻量迁移：旧库缺失的版本描述列在这里补齐。"""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(versions)").fetchall()}
    if "boundary_count" not in cols:
        conn.execute(
            "ALTER TABLE versions ADD COLUMN boundary_count INTEGER NOT NULL DEFAULT 0")


# ---------------------------------------------------------------- 待修清单

def store_backlog(conn: sqlite3.Connection, revision: int,
                  backlog: list[dict]) -> None:
    """在已开启的事务内用新清单整体替换待修清单。

    backlog 覆盖全部已登记界线（完全吻合的 segments 为空列表），这样查询
    既可给出"待修项"，也可给出每条界线的完整状态。
    """
    conn.execute("DELETE FROM boundary_backlog")
    conn.executemany(
        "INSERT INTO boundary_backlog "
        "(boundary_id, revision, left_parcel_id, right_parcel_id, start_xy, end_xy, "
        " segments, unmatched_length, total_length) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [(b["boundary_id"], revision, b["left_parcel_id"], b["right_parcel_id"],
          json.dumps(b["start"]), json.dumps(b["end"]),
          json.dumps(b["segments"]), b["unmatched_length"], b["total_length"])
         for b in backlog],
    )


def load_backlog(conn: sqlite3.Connection) -> list[dict]:
    """读取待修清单（登记/发布时物化，查询不再做几何计算）。"""
    rows = conn.execute(
        "SELECT boundary_id, revision, left_parcel_id, right_parcel_id, "
        "start_xy, end_xy, segments, unmatched_length, total_length "
        "FROM boundary_backlog ORDER BY boundary_id"
    ).fetchall()
    return [{
        "boundary_id": r[0],
        "revision": r[1],
        "left_parcel_id": r[2],
        "right_parcel_id": r[3],
        "start": json.loads(r[4]),
        "end": json.loads(r[5]),
        "segments": json.loads(r[6]),
        "unmatched_length": r[7],
        "total_length": r[8],
    } for r in rows]


def init_db() -> None:
    """建表，并防御性清理可能残留的未提交版本数据。

    正常路径下所有写都在单事务内完成，崩溃即回滚，下面的 DELETE 应当
    永远是 no-op；保留它作为"重启不留半版"的双保险。
    """
    conn = connect()
    try:
        conn.executescript(SCHEMA)
        _ensure_columns(conn)
        row = conn.execute("SELECT current_revision FROM meta WHERE id = 1").fetchone()
        if row is not None:
            current = row[0]
            conn.execute("BEGIN")
            try:
                conn.execute("DELETE FROM well_attributions WHERE revision > ?", (current,))
                conn.execute("DELETE FROM parcels WHERE revision > ?", (current,))
                conn.execute("DELETE FROM boundary_backlog WHERE revision > ?", (current,))
                conn.execute("DELETE FROM versions WHERE revision > ?", (current,))
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
    finally:
        conn.close()
