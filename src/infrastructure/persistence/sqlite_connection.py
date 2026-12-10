"""
SQLite 连接与 schema 初始化。
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from src.infrastructure.persistence.storage_names import DEFAULT_DATABASE_PATH


BUSY_TIMEOUT_MS = 5000

SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS app_metadata (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS tasks (
        id INTEGER PRIMARY KEY,
        task_name TEXT NOT NULL,
        enabled INTEGER NOT NULL,
        keyword TEXT NOT NULL,
        description TEXT,
        analyze_images INTEGER NOT NULL,
        max_pages INTEGER NOT NULL,
        personal_only INTEGER NOT NULL,
        min_price TEXT,
        max_price TEXT,
        cron TEXT,
        ai_prompt_base_file TEXT NOT NULL,
        ai_prompt_criteria_file TEXT NOT NULL,
        account_state_file TEXT,
        account_strategy TEXT NOT NULL,
        free_shipping INTEGER NOT NULL,
        new_publish_option TEXT,
        region TEXT,
        decision_mode TEXT NOT NULL,
        keyword_rules_json TEXT NOT NULL,
        is_running INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS result_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        result_filename TEXT NOT NULL,
        keyword TEXT NOT NULL,
        task_name TEXT NOT NULL,
        crawl_time TEXT NOT NULL,
        publish_time TEXT,
        price REAL,
        price_display TEXT,
        item_id TEXT,
        title TEXT,
        link TEXT,
        link_unique_key TEXT NOT NULL,
        seller_nickname TEXT,
        is_recommended INTEGER NOT NULL,
        analysis_source TEXT,
        keyword_hit_count INTEGER NOT NULL,
        value_score REAL,
        status TEXT NOT NULL DEFAULT 'active',
        listing_status TEXT NOT NULL DEFAULT 'unknown',
        sold_price REAL,
        sold_price_display TEXT,
        sold_price_source TEXT,
        sold_at TEXT,
        status_checked_at TEXT,
        status_source TEXT,
        status_raw_code INTEGER,
        delisted_streak INTEGER NOT NULL DEFAULT 0,
        search_text TEXT,
        memory_gb REAL,
        storage_gb REAL,
        raw_json TEXT NOT NULL,
        UNIQUE(result_filename, link_unique_key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS item_status_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        result_filename TEXT NOT NULL,
        item_id TEXT NOT NULL,
        from_status TEXT,
        to_status TEXT NOT NULL,
        price REAL,
        price_display TEXT,
        price_source TEXT,
        status_raw_code INTEGER,
        detected_at TEXT NOT NULL,
        run_id TEXT,
        detail_json TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS price_snapshots (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        keyword_slug TEXT NOT NULL,
        keyword TEXT NOT NULL,
        task_name TEXT NOT NULL,
        snapshot_time TEXT NOT NULL,
        snapshot_day TEXT NOT NULL,
        run_id TEXT NOT NULL,
        item_id TEXT NOT NULL,
        title TEXT,
        price REAL NOT NULL,
        price_display TEXT,
        tags_json TEXT NOT NULL,
        region TEXT,
        seller TEXT,
        publish_time TEXT,
        link TEXT,
        UNIQUE(keyword_slug, run_id, item_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS result_blacklist_rules (
        result_filename TEXT PRIMARY KEY,
        blacklist_keywords_json TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_tasks_name ON tasks(task_name)",
    """
    CREATE INDEX IF NOT EXISTS idx_results_filename_crawl
    ON result_items(result_filename, crawl_time DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_results_filename_publish
    ON result_items(result_filename, publish_time DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_results_filename_price
    ON result_items(result_filename, price DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_results_filename_recommended
    ON result_items(result_filename, is_recommended, analysis_source, crawl_time DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_snapshots_keyword_time
    ON price_snapshots(keyword_slug, snapshot_time DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_snapshots_keyword_item_time
    ON price_snapshots(keyword_slug, item_id, snapshot_time DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_status_events_filename_item
    ON item_status_events(result_filename, item_id, detected_at DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_status_events_filename_day
    ON item_status_events(result_filename, detected_at DESC)
    """,
)


# result_items 的商品在售状态列。列名与 DDL 都是模块内固定的常量，
# 不是用户输入，拼进 ALTER TABLE 是安全的。
LISTING_STATUS_COLUMNS: tuple[tuple[str, str], ...] = (
    ("listing_status", "TEXT NOT NULL DEFAULT 'unknown'"),
    ("sold_price", "REAL"),
    ("sold_price_display", "TEXT"),
    ("sold_price_source", "TEXT"),
    ("sold_at", "TEXT"),
    ("status_checked_at", "TEXT"),
    ("status_source", "TEXT"),
    ("status_raw_code", "INTEGER"),
    ("delisted_streak", "INTEGER NOT NULL DEFAULT 0"),
)

# 对话找商品用的检索列：规范化后的可检索文本，以及入库时预提取的容量。
SEARCH_INDEX_COLUMNS: tuple[tuple[str, str], ...] = (
    ("search_text", "TEXT"),
    ("memory_gb", "REAL"),
    ("storage_gb", "REAL"),
)

SEARCH_INDEX_MIGRATION_KEY = "migration:result_items_search_index_v1"

# FTS5 外部内容表：只索引标题和可检索文本，rowid 对应 result_items.id。
# 触发器里统一用 coalesce，避免 title / search_text 为 NULL 时 'delete' 指令
# 与索引里实际存的值对不上，导致旧条目删不掉。
_FTS_STATEMENTS = (
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS result_items_fts USING fts5(
        title,
        search_text,
        content='result_items',
        content_rowid='id',
        tokenize='unicode61'
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS result_items_fts_ai AFTER INSERT ON result_items BEGIN
        INSERT INTO result_items_fts(rowid, title, search_text)
        VALUES (new.id, coalesce(new.title, ''), coalesce(new.search_text, ''));
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS result_items_fts_ad AFTER DELETE ON result_items BEGIN
        INSERT INTO result_items_fts(result_items_fts, rowid, title, search_text)
        VALUES ('delete', old.id, coalesce(old.title, ''), coalesce(old.search_text, ''));
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS result_items_fts_au
    AFTER UPDATE OF title, search_text ON result_items BEGIN
        INSERT INTO result_items_fts(result_items_fts, rowid, title, search_text)
        VALUES ('delete', old.id, coalesce(old.title, ''), coalesce(old.search_text, ''));
        INSERT INTO result_items_fts(rowid, title, search_text)
        VALUES (new.id, coalesce(new.title, ''), coalesce(new.search_text, ''));
    END
    """,
)


def get_database_path() -> str:
    return os.getenv("APP_DATABASE_FILE", DEFAULT_DATABASE_PATH)


def _prepare_database_file(path: str) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)


def _apply_pragmas(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")


def parse_value_score(value: object) -> float | None:
    """将 ai_analysis.value_score 解析为有限浮点数，无法解析时返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        score = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(score) or math.isinf(score):
        return None
    return score


def init_schema(conn: sqlite3.Connection) -> None:
    for statement in SCHEMA_STATEMENTS:
        conn.execute(statement)
    _migrate_result_items_status(conn)
    _migrate_result_items_listing_status(conn)
    _migrate_result_items_value_score(conn)
    _migrate_result_items_search_index(conn)
    conn.commit()


def _migrate_result_items_status(conn: sqlite3.Connection) -> None:
    """为 result_items 表添加 status 列（仅执行一次）。"""
    row = conn.execute(
        "SELECT value FROM app_metadata WHERE key = 'migration:result_items_status'"
    ).fetchone()
    if row is not None:
        return
    cols = [r[1] for r in conn.execute("PRAGMA table_info(result_items)").fetchall()]
    if "status" not in cols:
        conn.execute(
            "ALTER TABLE result_items ADD COLUMN status TEXT NOT NULL DEFAULT 'active'"
        )
    conn.execute(
        "INSERT OR REPLACE INTO app_metadata(key, value) VALUES ('migration:result_items_status', 'done')"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_results_filename_status_crawl"
        " ON result_items(result_filename, status, crawl_time DESC)"
    )


def _migrate_result_items_listing_status(conn: sqlite3.Connection) -> None:
    """为 result_items 表添加商品在售状态相关列。

    ``status`` 列表示记录的可见性（active/hidden/expired），
    而这里新增的 ``listing_status`` 表示商品在闲鱼上的真实状态
    （active/sold/delisted/unknown）。两者语义不同，不能合并。

    每次启动都检查并补齐缺失的列，而不是「跑一次就打标记」：
    否则后续再加字段时，已经迁移过的库永远补不上新列。
    """
    cols = [r[1] for r in conn.execute("PRAGMA table_info(result_items)").fetchall()]
    for column_name, column_ddl in LISTING_STATUS_COLUMNS:
        if column_name not in cols:
            conn.execute(
                f"ALTER TABLE result_items ADD COLUMN {column_name} {column_ddl}"
            )
    conn.execute(
        "INSERT OR REPLACE INTO app_metadata(key, value)"
        " VALUES ('migration:result_items_listing_status', 'done')"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_results_filename_listing_status"
        " ON result_items(result_filename, listing_status, crawl_time DESC)"
    )


def _migrate_result_items_value_score(conn: sqlite3.Connection) -> None:
    """为 result_items 表添加 value_score 列，并从 raw_json 回填历史记录。"""
    cols = [r[1] for r in conn.execute("PRAGMA table_info(result_items)").fetchall()]
    if "value_score" not in cols:
        conn.execute("ALTER TABLE result_items ADD COLUMN value_score REAL")

    row = conn.execute(
        "SELECT value FROM app_metadata WHERE key = 'migration:result_items_value_score'"
    ).fetchone()
    if row is None:
        rows = conn.execute(
            "SELECT id, raw_json FROM result_items WHERE value_score IS NULL"
        ).fetchall()
        updates: list[tuple[float, int]] = []
        for record_row in rows:
            try:
                record = json.loads(record_row[1])
            except (TypeError, json.JSONDecodeError):
                continue
            analysis = (record or {}).get("ai_analysis") or {}
            score = parse_value_score(analysis.get("value_score"))
            if score is not None:
                updates.append((score, record_row[0]))
        if updates:
            conn.executemany(
                "UPDATE result_items SET value_score = ? WHERE id = ?",
                updates,
            )
        conn.execute(
            "INSERT OR REPLACE INTO app_metadata(key, value)"
            " VALUES ('migration:result_items_value_score', 'done')"
        )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_results_filename_value_score"
        " ON result_items(result_filename, value_score DESC)"
    )


def _create_fts_index(conn: sqlite3.Connection) -> bool:
    """建立 FTS5 虚表与同步触发器；运行环境没编译 FTS5 时静默降级。"""
    for statement in _FTS_STATEMENTS:
        try:
            conn.execute(statement)
        except (sqlite3.OperationalError, sqlite3.DatabaseError):
            # 没编译 FTS5 的 SQLite 无法建立虚表，检索层会回退到纯 SQL + 原文核对。
            return False
    return True


def _rebuild_fts_index(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("INSERT INTO result_items_fts(result_items_fts) VALUES('rebuild')")
    except (sqlite3.OperationalError, sqlite3.DatabaseError):
        # 索引重建失败不影响主流程：检索层还有 Python 侧的精确核对兜底。
        pass


def _backfill_search_columns(conn: sqlite3.Connection) -> None:
    """从 raw_json 算出检索列，补齐存量记录。"""
    # 局部导入：product_search_fields 只依赖关键词规则引擎，不会形成循环引用。
    from src.services.product_search_fields import build_search_fields

    rows = conn.execute(
        "SELECT id, raw_json FROM result_items"
        " WHERE search_text IS NULL OR memory_gb IS NULL OR storage_gb IS NULL"
    ).fetchall()
    updates: list[tuple[str, float | None, float | None, int]] = []
    for record_row in rows:
        try:
            record = json.loads(record_row[1])
        except (TypeError, ValueError):
            continue
        if not isinstance(record, dict):
            continue
        fields = build_search_fields(record.get("商品信息") or {})
        updates.append(
            (fields["search_text"], fields["memory_gb"], fields["storage_gb"], record_row[0])
        )
    if updates:
        conn.executemany(
            "UPDATE result_items SET search_text = ?, memory_gb = ?, storage_gb = ? WHERE id = ?",
            updates,
        )

    # 标题为 NULL 时 FTS5 触发器的 'delete' 指令对不上索引里的值，先补成空串。
    conn.execute("UPDATE result_items SET title = '' WHERE title IS NULL")


def _migrate_result_items_search_index(conn: sqlite3.Connection) -> None:
    """为对话找商品补齐检索列、FTS5 索引，并回填存量记录。

    列、复合索引和 FTS5 结构每次启动都会检查并补齐（与 listing_status 迁移同一
    思路：只跑一次就打标记的话，后续新增的字段永远补不上）；存量数据的回填只在
    标记缺失时执行一次。

    回填必须排在建 FTS5 **之前**：存量行还不在索引里，这时触发器的 'delete'
    指令找不到对应条目，SQLite 会直接报 "database disk image is malformed"。
    """
    cols = [r[1] for r in conn.execute("PRAGMA table_info(result_items)").fetchall()]
    for column_name, column_ddl in SEARCH_INDEX_COLUMNS:
        if column_name not in cols:
            conn.execute(
                f"ALTER TABLE result_items ADD COLUMN {column_name} {column_ddl}"
            )

    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_results_chat_filter"
        " ON result_items(task_name, status, listing_status, price)"
    )

    needs_backfill = (
        conn.execute(
            "SELECT value FROM app_metadata WHERE key = ?",
            (SEARCH_INDEX_MIGRATION_KEY,),
        ).fetchone()
        is None
    )
    if needs_backfill:
        _backfill_search_columns(conn)

    fts_ready = _create_fts_index(conn)
    if fts_ready and needs_backfill:
        _rebuild_fts_index(conn)

    if needs_backfill:
        conn.execute(
            "INSERT OR REPLACE INTO app_metadata(key, value) VALUES (?, 'done')",
            (SEARCH_INDEX_MIGRATION_KEY,),
        )


@contextmanager
def sqlite_connection(
    db_path: str | None = None,
    *,
    read_only: bool = False,
) -> Iterator[sqlite3.Connection]:
    path = db_path or get_database_path()
    if read_only:
        uri = f"{Path(path).resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=BUSY_TIMEOUT_MS / 1000)
    else:
        _prepare_database_file(path)
        conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        if read_only:
            conn.execute("BEGIN")
        else:
            _apply_pragmas(conn)
        yield conn
    finally:
        conn.close()
