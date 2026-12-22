"""数据库访问：本地使用 SQLite，发布环境在设置了 DATABASE_URL 时使用 Postgres。"""

from __future__ import annotations

import os
import shutil
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SQLITE = ROOT / "data" / "prompts.db"
PUBLISH_APP_DIR = Path("/www/wwwroot/apps/prompt-platform")
PUBLISH_SQLITE = Path("/www/wwwroot/app-data/prompt-platform/prompts.db")

_lock = threading.RLock()
_sqlite: sqlite3.Connection | None = None
_pg = None


def database_url() -> str:
    return (os.environ.get("DATABASE_URL") or "").strip()


def using_postgres() -> bool:
    return database_url() != ""


def published() -> bool:
    return (os.environ.get("CURSOR_APP_ID") or "").strip() != ""


def using_publish_storage() -> bool:
    return PUBLISH_APP_DIR.exists() or Path("/www/wwwroot/app-config/prompt-platform.env").exists()


def sqlite_path() -> Path:
    override = (os.environ.get("PROMPT_DB") or "").strip()
    if override:
        return Path(override)
    if using_publish_storage():
        return PUBLISH_SQLITE
    return DEFAULT_SQLITE


def _sqlite_inside_app(path: Path) -> bool:
    try:
        path.resolve().relative_to(ROOT.resolve())
        return True
    except ValueError:
        return False


def _copy_sqlite_file(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)
    for suffix in ("-wal", "-shm", "-journal"):
        extra = Path(str(source) + suffix)
        if extra.exists():
            shutil.copy2(extra, Path(str(target) + suffix))


def prepare_sqlite_storage() -> Path:
    """发布时把数据库放到应用目录外。已有线上库文件不覆盖。"""
    path = sqlite_path()
    if using_postgres():
        return path
    if path.exists():
        return path
    legacy = DEFAULT_SQLITE
    if legacy.exists() and path.resolve() != legacy.resolve():
        _copy_sqlite_file(legacy, path)
    return path


def _ensure_can_open() -> None:
    if published() and not using_postgres() and _sqlite_inside_app(sqlite_path()):
        raise RuntimeError("发布环境不能把数据库写在应用目录里，重新发布会覆盖这些文件")


def connect_sqlite() -> sqlite3.Connection:
    global _sqlite
    if _sqlite is None:
        path = prepare_sqlite_storage()
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        _sqlite = conn
    return _sqlite


def connect_pg():
    global _pg
    if _pg is None:
        import psycopg
        from psycopg.rows import dict_row

        _pg = psycopg.connect(database_url(), row_factory=dict_row, autocommit=False)
    return _pg


def reset_connections() -> None:
    """测试用：关闭连接，便于切换临时库。"""
    global _sqlite, _pg
    with _lock:
        if _sqlite is not None:
            _sqlite.close()
            _sqlite = None
        if _pg is not None:
            _pg.close()
            _pg = None


def _adapt(sql: str) -> str:
    if using_postgres():
        return sql.replace("?", "%s")
    return sql


def execute(sql: str, params: tuple | list = ()) -> None:
    with _lock:
        if using_postgres():
            conn = connect_pg()
            with conn.cursor() as cur:
                cur.execute(_adapt(sql), params)
            conn.commit()
        else:
            conn = connect_sqlite()
            conn.execute(sql, params)
            conn.commit()


def executemany(sql: str, seq: list[tuple]) -> None:
    with _lock:
        if using_postgres():
            conn = connect_pg()
            with conn.cursor() as cur:
                cur.executemany(_adapt(sql), seq)
            conn.commit()
        else:
            conn = connect_sqlite()
            conn.executemany(sql, seq)
            conn.commit()


def query(sql: str, params: tuple | list = ()) -> list[dict]:
    with _lock:
        if using_postgres():
            conn = connect_pg()
            with conn.cursor() as cur:
                cur.execute(_adapt(sql), params)
                rows = cur.fetchall()
            return [dict(row) for row in rows]
        conn = connect_sqlite()
        rows = conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]


def query_one(sql: str, params: tuple | list = ()) -> dict | None:
    rows = query(sql, params)
    return rows[0] if rows else None


def insert(sql: str, params: tuple | list = ()) -> int:
    with _lock:
        if using_postgres():
            conn = connect_pg()
            statement = _adapt(sql)
            if "RETURNING" not in statement.upper():
                statement = statement.rstrip().rstrip(";") + " RETURNING id"
            with conn.cursor() as cur:
                cur.execute(statement, params)
                row = cur.fetchone()
            conn.commit()
            return int(row["id"])
        conn = connect_sqlite()
        cur = conn.execute(sql, params)
        conn.commit()
        return int(cur.lastrowid)


@contextmanager
def transaction():
    with _lock:
        if using_postgres():
            conn = connect_pg()
            try:
                yield
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        else:
            conn = connect_sqlite()
            try:
                yield
                conn.commit()
            except Exception:
                conn.rollback()
                raise


SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS domains (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL UNIQUE,
  description TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS prompts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  title TEXT NOT NULL,
  content TEXT NOT NULL,
  source TEXT NOT NULL DEFAULT '',
  source_url TEXT NOT NULL DEFAULT '',
  license_note TEXT NOT NULL DEFAULT '',
  tags TEXT NOT NULL DEFAULT '',
  domain_id INTEGER REFERENCES domains(id),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  current_version INTEGER NOT NULL DEFAULT 1,
  usage_count INTEGER NOT NULL DEFAULT 0,
  rating_sum INTEGER NOT NULL DEFAULT 0,
  rating_count INTEGER NOT NULL DEFAULT 0,
  content_hash TEXT NOT NULL,
  origin TEXT NOT NULL DEFAULT 'manual',
  user_modified INTEGER NOT NULL DEFAULT 0,
  source_quality REAL NOT NULL DEFAULT 0.7
);
CREATE TABLE IF NOT EXISTS prompt_versions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  prompt_id INTEGER NOT NULL REFERENCES prompts(id),
  version INTEGER NOT NULL,
  title TEXT NOT NULL,
  content TEXT NOT NULL,
  note TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  UNIQUE (prompt_id, version)
);
CREATE TABLE IF NOT EXISTS sources (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  url TEXT NOT NULL UNIQUE,
  source_type TEXT NOT NULL,
  license_note TEXT NOT NULL DEFAULT '',
  enabled INTEGER NOT NULL DEFAULT 1,
  quality REAL NOT NULL DEFAULT 0.7,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS collection_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  trigger TEXT NOT NULL,
  status TEXT NOT NULL,
  added INTEGER NOT NULL DEFAULT 0,
  updated INTEGER NOT NULL DEFAULT 0,
  skipped INTEGER NOT NULL DEFAULT 0,
  failed_sources INTEGER NOT NULL DEFAULT 0,
  log_text TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS test_cases (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  prompt_id INTEGER REFERENCES prompts(id),
  domain_id INTEGER REFERENCES domains(id),
  name TEXT NOT NULL,
  input_text TEXT NOT NULL DEFAULT '',
  expected_notes TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS evaluations (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  prompt_id INTEGER NOT NULL REFERENCES prompts(id),
  version INTEGER NOT NULL,
  method TEXT NOT NULL,
  relevance REAL NOT NULL,
  accuracy REAL NOT NULL,
  completeness REAL NOT NULL,
  clarity REAL NOT NULL,
  format_compliance REAL NOT NULL,
  overall REAL NOT NULL,
  rationale TEXT NOT NULL DEFAULT '',
  test_case_id INTEGER REFERENCES test_cases(id),
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS app_meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS schema_migrations (
  name TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS recommend_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  scene TEXT NOT NULL,
  domain_id INTEGER REFERENCES domains(id),
  domain_name TEXT NOT NULL DEFAULT '',
  method TEXT NOT NULL DEFAULT '',
  guessed_domain TEXT NOT NULL DEFAULT '',
  source TEXT NOT NULL DEFAULT 'web',
  agent_name TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'pending',
  item_count INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  submitted_at TEXT
);
CREATE TABLE IF NOT EXISTS recommend_results (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id INTEGER NOT NULL REFERENCES recommend_runs(id),
  prompt_id INTEGER,
  rank INTEGER NOT NULL,
  title TEXT NOT NULL,
  domain_name TEXT NOT NULL DEFAULT '',
  version INTEGER NOT NULL DEFAULT 1,
  match INTEGER NOT NULL DEFAULT 0,
  score REAL NOT NULL DEFAULT 0,
  reasons TEXT NOT NULL DEFAULT '[]',
  content TEXT NOT NULL DEFAULT '',
  source TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS recommend_feedback (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id INTEGER NOT NULL UNIQUE REFERENCES recommend_runs(id),
  prompt_id INTEGER,
  agent_name TEXT NOT NULL DEFAULT '',
  integrated_result TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_prompts_hash ON prompts(content_hash);
CREATE INDEX IF NOT EXISTS idx_prompts_domain ON prompts(domain_id);
CREATE INDEX IF NOT EXISTS idx_prompts_source_url ON prompts(source_url);
CREATE INDEX IF NOT EXISTS idx_versions_prompt ON prompt_versions(prompt_id);
CREATE INDEX IF NOT EXISTS idx_eval_prompt ON evaluations(prompt_id, version);
CREATE INDEX IF NOT EXISTS idx_recommend_runs_created ON recommend_runs(created_at);
CREATE INDEX IF NOT EXISTS idx_recommend_results_run ON recommend_results(run_id, rank);
"""


def init_db() -> None:
    _ensure_can_open()
    if using_postgres():
        conn = connect_pg()
        with conn.cursor() as cur:
            cur.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations (name TEXT PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW())"
            )
            cur.execute("SELECT name FROM schema_migrations")
            done = {row["name"] for row in cur.fetchall()}
            migrations = sorted((ROOT / "migrations").glob("*.sql"))
            for path in migrations:
                if path.name in done:
                    continue
                cur.execute(path.read_text(encoding="utf-8"))
                cur.execute("INSERT INTO schema_migrations (name) VALUES (%s)", (path.name,))
        conn.commit()
        return
    conn = connect_sqlite()
    conn.executescript(SQLITE_SCHEMA)
    conn.commit()


def meta_get(key: str) -> str | None:
    row = query_one("SELECT value FROM app_meta WHERE key = ?", (key,))
    return None if row is None else str(row["value"])


def meta_set(key: str, value: str) -> None:
    existing = query_one("SELECT key FROM app_meta WHERE key = ?", (key,))
    if existing:
        execute("UPDATE app_meta SET value = ? WHERE key = ?", (value, key))
    else:
        execute("INSERT INTO app_meta (key, value) VALUES (?, ?)", (key, value))
