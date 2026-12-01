"""SQLite 访问层：每请求一个连接，写操作以 BEGIN IMMEDIATE 串行化。"""
import sqlite3

from flask import current_app, g

# 巡检历史在库里只保留最近入库的这么多条（故故障首条失败除外）。
HISTORY_LIMIT = 20

SCHEMA = """
CREATE TABLE IF NOT EXISTS probe (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL UNIQUE,
    url        TEXT NOT NULL,
    role       TEXT NOT NULL CHECK (role IN ('primary', 'standby')),
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS config_meta (
    id               INTEGER PRIMARY KEY CHECK (id = 1),
    resource_version INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS probe_run (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    probe_id    INTEGER,
    probe_name  TEXT NOT NULL,
    probe_role  TEXT NOT NULL,
    url         TEXT NOT NULL,
    ok          INTEGER NOT NULL,
    status_code INTEGER,
    elapsed_ms  INTEGER,
    error       TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 每台探针（按 probe.id 识别实例）当前故障的首条失败。
-- 该行存在期间，对应 probe_run 即使落到最近 HISTORY_LIMIT 条之外也保留。
CREATE TABLE IF NOT EXISTS probe_first_failure (
    probe_id INTEGER PRIMARY KEY REFERENCES probe(id) ON DELETE CASCADE,
    run_id   INTEGER NOT NULL UNIQUE REFERENCES probe_run(id) ON DELETE CASCADE
);
"""


def get_db():
    if "db" not in g:
        conn = sqlite3.connect(
            current_app.config["DB_PATH"],
            detect_types=sqlite3.PARSE_DECLTYPES,
            timeout=15,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        g.db = conn
    return g.db


def close_db(exc=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def trim_history(db, limit=HISTORY_LIMIT):
    """删除普通历史里超出最近 limit 条的行，故障首条失败额外保留。"""
    db.execute(
        "DELETE FROM probe_run "
        "WHERE id NOT IN (SELECT id FROM probe_run ORDER BY id DESC LIMIT ?) "
        "  AND NOT EXISTS ("
        "      SELECT 1 FROM probe_first_failure f WHERE f.run_id = probe_run.id"
        "  )",
        (limit,),
    )


def _migrate_probe_run(db):
    """旧库升级：补 probe_id 列；历史按新规则收紧，故障从新结果重新跟踪。"""
    columns = {row["name"] for row in db.execute("PRAGMA table_info(probe_run)")}
    if "probe_id" not in columns:
        # 旧行不追溯归属：升级前已有结果只按普通历史处理，不生成故障留存。
        db.execute("ALTER TABLE probe_run ADD COLUMN probe_id INTEGER")


def init_db():
    db = get_db()
    db.executescript(SCHEMA)
    db.execute("BEGIN IMMEDIATE")
    try:
        _migrate_probe_run(db)
        # 索引须在补列之后建：旧库的 probe_run 原本没有 probe_id 列
        db.execute(
            "CREATE INDEX IF NOT EXISTS idx_probe_run_probe_id "
            "ON probe_run(probe_id)"
        )
        trim_history(db)
        db.commit()
    except Exception:
        db.rollback()
        raise
