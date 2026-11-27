"""SQLite 连接与表结构。"""
from __future__ import annotations

import os
import sqlite3
from datetime import datetime

from flask import current_app, g

SCHEMA = """
CREATE TABLE IF NOT EXISTS cases (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL,
    sample_set  TEXT,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS slots (
    case_id     INTEGER NOT NULL,
    slot        TEXT NOT NULL,
    filename    TEXT,
    csv_text    TEXT NOT NULL,
    encoding    TEXT,
    delimiter   TEXT,
    has_header  INTEGER,
    n_rows      INTEGER NOT NULL DEFAULT 0,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (case_id, slot),
    FOREIGN KEY (case_id) REFERENCES cases(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS row_values (
    case_id     INTEGER NOT NULL,
    slot        TEXT NOT NULL,
    row_idx     INTEGER NOT NULL,
    lineno      INTEGER,
    col_key     TEXT,
    col_value   TEXT,
    PRIMARY KEY (case_id, slot, row_idx)
);
CREATE INDEX IF NOT EXISTS idx_row_values_case_slot
    ON row_values(case_id, slot, row_idx);

CREATE TABLE IF NOT EXISTS results (
    case_id        INTEGER PRIMARY KEY,
    payload        TEXT NOT NULL,
    endpoints_ok   INTEGER NOT NULL,
    usable_count   INTEGER NOT NULL,
    total_delta    TEXT,
    computed_at    TEXT NOT NULL,
    FOREIGN KEY (case_id) REFERENCES cases(id) ON DELETE CASCADE
);

-- 试装会话：一次“未标新旧六份文件 + 两个核定总量”的上传对应一行。
-- token 唯一，因此另开网页再次试装会得到新会话，不会顶掉旧文件。
CREATE TABLE IF NOT EXISTS fit_sessions (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    token          TEXT NOT NULL UNIQUE,
    case_name      TEXT,
    old_total      TEXT,
    new_total      TEXT,
    candidates     TEXT NOT NULL DEFAULT '[]',
    result_json    TEXT,
    io_audit       TEXT,
    status         TEXT NOT NULL DEFAULT 'open',  -- open / confirmed
    choice_code    TEXT,
    case_id        INTEGER,
    preview_error  TEXT,
    created_at     TEXT NOT NULL,
    confirmed_at   TEXT,
    FOREIGN KEY (case_id) REFERENCES cases(id) ON DELETE SET NULL
);

-- 每次试装上传的原始文件字节，按 (会话, 表类, 类内序号 0/1) 保存。
-- 确认建案例时只从这里取“当次上传的文件”。
CREATE TABLE IF NOT EXISTS fit_files (
    token      TEXT NOT NULL,
    kind       TEXT NOT NULL,
    idx        INTEGER NOT NULL,
    filename   TEXT,
    data       BLOB NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (token, kind, idx)
);
CREATE INDEX IF NOT EXISTS idx_fit_files_token ON fit_files(token);
"""


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        path = current_app.config["DB_PATH"]
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        conn = sqlite3.connect(path, isolation_level=None, timeout=30)  # 自管事务
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 30000")
        g.db = conn
    return g.db


def close_db(_exc=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db(path: str) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None, timeout=30)
    try:
        conn.execute("PRAGMA busy_timeout = 30000")
        conn.executescript(SCHEMA)
    finally:
        conn.close()


def init_app(app) -> None:
    app.teardown_appcontext(close_db)
    with app.app_context():
        init_db(app.config["DB_PATH"])
