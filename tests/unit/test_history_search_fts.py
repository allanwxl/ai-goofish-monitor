"""SQLite 检索列、FTS5 索引与价格概览的验收测试。"""
import asyncio
import json
import sqlite3
from datetime import datetime, timedelta

import pytest

from src.infrastructure.persistence.sqlite_bootstrap import bootstrap_sqlite_storage
from src.infrastructure.persistence.sqlite_connection import (
    SEARCH_INDEX_MIGRATION_KEY,
    init_schema,
    sqlite_connection,
)
from src.services.history_search_service import (
    describe_conditions,
    get_price_overview,
    search_history_items,
)
from src.services.result_storage_service import save_result_record


def _record(item_id, task_name, price, title, *, crawl_minute=0):
    return {
        "爬取时间": f"2026-01-02T09:{crawl_minute:02d}:00",
        "搜索关键字": task_name,
        "任务名称": task_name,
        "商品信息": {
            "商品ID": item_id,
            "商品标题": title,
            "商品链接": f"https://www.goofish.com/item?id={item_id}",
            "当前售价": price,
        },
        "卖家信息": {"卖家昵称": f"卖家{item_id}"},
        "ai_analysis": {"analysis_source": "ai", "is_recommended": True, "reason": "ok"},
    }


SEED = [
    _record("A", "笔记本", "¥3000", "苹果笔记本电脑 MacBook Air M1 16GB 内存", crawl_minute=1),
    _record("B", "笔记本", "¥2800", "MacBook Air M1a 16GB 内存", crawl_minute=2),
    _record("C", "笔记本", "¥2600", "MacBook Air M1 256GB 硬盘", crawl_minute=3),
    _record("D", "笔记本", "¥2700", "MacBook Air M1 16GB 内存", crawl_minute=4),
]


@pytest.fixture()
def seeded_db(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    bootstrap_sqlite_storage()
    for record in SEED:
        asyncio.run(save_result_record(record, record["搜索关键字"]))
    return tmp_path


def _search(condition_overrides=None, **query):
    conditions = {
        "task_name": None,
        "min_price": None,
        "max_price": None,
        "include_hidden": False,
        "keywords": [],
        "specs": [],
    }
    conditions.update(condition_overrides or {})
    result = asyncio.run(search_history_items(conditions, **query))
    return sorted(item["item_id"] for item in result["items"]), result


def _set_listing_status(item_id: str, listing_status: str) -> None:
    with sqlite_connection() as conn:
        conn.execute(
            "UPDATE result_items SET listing_status = ? WHERE item_id = ?",
            (listing_status, item_id),
        )
        conn.commit()


# ── schema 与回填 ───────────────────────────────────────────────────────


def test_schema_creates_search_columns_and_fts_table(seeded_db):
    with sqlite_connection() as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(result_items)").fetchall()}
        assert {"search_text", "memory_gb", "storage_gb"} <= columns

        tables = {
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'trigger')"
            ).fetchall()
        }
        assert "result_items_fts" in tables
        assert {"result_items_fts_ai", "result_items_fts_ad", "result_items_fts_au"} <= tables

        indexes = {
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            ).fetchall()
        }
        assert "idx_results_chat_filter" in indexes

        row = conn.execute(
            "SELECT search_text, memory_gb, storage_gb FROM result_items WHERE item_id = 'A'"
        ).fetchone()
        # CJK 字符之间补了空格，ASCII 词组保持完整。
        assert "macbook air m1" in row["search_text"]
        assert "笔 记 本" in row["search_text"]
        assert row["memory_gb"] == 16.0
        assert row["storage_gb"] is None


def test_existing_rows_are_backfilled_once(seeded_db):
    # 模拟旧库：把检索列清空，并抹掉迁移完成标记。
    with sqlite_connection() as conn:
        conn.execute(
            "UPDATE result_items SET search_text = NULL, memory_gb = NULL, storage_gb = NULL"
        )
        conn.execute("DELETE FROM app_metadata WHERE key = ?", (SEARCH_INDEX_MIGRATION_KEY,))
        conn.commit()

    with sqlite_connection() as conn:
        init_schema(conn)
        rows = conn.execute(
            "SELECT item_id, search_text, memory_gb, storage_gb"
            " FROM result_items ORDER BY item_id"
        ).fetchall()
        assert all(row["search_text"] for row in rows)
        by_id = {row["item_id"]: row for row in rows}
        assert by_id["A"]["memory_gb"] == 16.0
        # C 只写了硬盘：内存无法确认，硬盘能确认。
        assert by_id["C"]["memory_gb"] is None
        assert by_id["C"]["storage_gb"] == 256.0

        marked = conn.execute(
            "SELECT value FROM app_metadata WHERE key = ?", (SEARCH_INDEX_MIGRATION_KEY,)
        ).fetchone()
        assert marked is not None

        # FTS5 索引也要跟着重建，中文子串才能命中。
        hits = conn.execute(
            "SELECT rowid FROM result_items_fts WHERE result_items_fts MATCH ?",
            ('"笔 记 本"',),
        ).fetchall()
        assert hits


# ── FTS5 召回 ───────────────────────────────────────────────────────────


def test_chinese_substring_is_recalled(seeded_db):
    ids, result = _search({"keywords": [{"label": "品类 笔记本", "phrases": ["笔记本"]}]})
    # 「笔记本」必须命中「苹果笔记本电脑」，连续中文不能被当成一个 token。
    assert ids == ["A"]
    evidence = result["items"][0]["evidence"]
    assert any(entry["condition"] == "品类 笔记本" for entry in evidence)


def test_ascii_phrase_keeps_word_boundary(seeded_db):
    ids, _ = _search({"keywords": [{"label": "机型 M1", "phrases": ["m1"]}]})
    # m1 不能误命中 m1a。
    assert ids == ["A", "C", "D"]
    assert "B" not in ids


def test_multi_word_ascii_phrase_matches(seeded_db):
    ids, _ = _search({"keywords": [{"label": "机型", "phrases": ["macbook air m1"]}]})
    assert ids == ["A", "C", "D"]


# ── 仅看在售 ────────────────────────────────────────────────────────────


def test_only_available_filters_sold_and_delisted(seeded_db):
    _set_listing_status("A", "sold")
    _set_listing_status("B", "delisted")
    _set_listing_status("C", "active")
    # D 保持默认的 unknown

    ids, result = _search({"only_available": True})
    assert ids == ["C", "D"]

    ids, _ = _search()
    assert ids == ["A", "B", "C", "D"]

    by_id = {item["item_id"]: item for item in result["items"]}
    assert by_id["C"]["listing_status"] == "active"
    assert by_id["D"]["listing_status"] == "unknown"
    assert by_id["C"]["is_recommended"] is True


def test_describe_conditions_appends_only_available():
    assert describe_conditions({"only_available": True}) == ["仅看在售"]
    assert describe_conditions({"only_available": False}) == []


# ── 价格概览 ────────────────────────────────────────────────────────────


def _insert_snapshot(task_name: str, item_id: str, price: float, *, days_ago: int = 0) -> None:
    moment = datetime.now() - timedelta(days=days_ago)
    with sqlite_connection() as conn:
        conn.execute(
            """
            INSERT INTO price_snapshots (
                keyword_slug, keyword, task_name, snapshot_time, snapshot_day, run_id,
                item_id, title, price, price_display, tags_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "slug",
                "笔记本",
                task_name,
                moment.isoformat(timespec="seconds"),
                moment.date().isoformat(),
                f"run-{item_id}-{days_ago}",
                item_id,
                "标题",
                price,
                f"¥{price}",
                json.dumps([], ensure_ascii=False),
            ),
        )
        conn.commit()


def test_price_overview_prefers_recent_snapshots(seeded_db):
    for item_id, price in [("A", 1000), ("B", 2000), ("C", 3000), ("D", 4000)]:
        _insert_snapshot("笔记本", item_id, price)
    # 超过 30 天的旧快照不计入。
    _insert_snapshot("笔记本", "OLD", 99999, days_ago=60)

    overview = asyncio.run(get_price_overview("笔记本"))
    assert overview["source"] == "price_snapshots"
    assert overview["count"] == 4
    assert overview["min_price"] == 1000
    assert overview["max_price"] == 4000
    assert overview["median_price"] == 2500
    assert overview["avg_price"] == 2500


def test_price_overview_falls_back_to_active_items(seeded_db):
    overview = asyncio.run(get_price_overview())
    assert overview["source"] == "result_items"
    assert overview["count"] == 4
    assert overview["min_price"] == 2600
    assert overview["max_price"] == 3000


def test_price_overview_handles_missing_database(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("APP_DATABASE_FILE", str(tmp_path / "absent.sqlite3"))
    overview = asyncio.run(get_price_overview())
    assert overview["count"] == 0 and overview["source"] == "none"


def test_search_survives_database_without_fts5(seeded_db, monkeypatch):
    """没编译 FTS5 的环境不能直接报错，检索层要退回纯 SQL 路径。"""
    import src.services.history_search_service as service

    monkeypatch.setattr(service, "_fts_ready", lambda conn: False)
    ids, _ = _search({"keywords": [{"label": "品类 笔记本", "phrases": ["笔记本"]}]})
    assert ids == ["A"]


def test_fts_query_is_ignored_when_no_usable_phrase(seeded_db):
    ids, _ = _search({"keywords": [{"label": "空", "phrases": ["!!!"]}]})
    assert ids == []


def test_search_text_is_not_used_as_evidence_source(seeded_db):
    """FTS5 只负责缩小候选，证据必须回到商品原文。"""
    _, result = _search({"keywords": [{"label": "机型", "phrases": ["macbook air m1"]}]})
    evidence = result["items"][0]["evidence"]
    keyword_evidence = next(entry for entry in evidence if entry["condition"] == "机型")
    assert keyword_evidence["field"] == "商品标题"
    assert "MacBook Air M1" in keyword_evidence["text"]
