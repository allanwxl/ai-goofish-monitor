import asyncio

import pytest

from src.infrastructure.persistence.sqlite_bootstrap import bootstrap_sqlite_storage
from src.services.history_search_service import (
    describe_conditions,
    list_history_task_names,
    search_history_items,
)
from src.services.result_storage_service import (
    save_result_blacklist_keywords,
    save_result_record,
    update_item_status,
)


_CRAWL_COUNTER = iter(range(60))


def _record(item_id, task_name, price, title, *, keyword=None, tags=None):
    minute = next(_CRAWL_COUNTER)
    return {
        "爬取时间": f"2026-01-02T09:{minute:02d}:00",
        "搜索关键字": keyword or task_name or "misc",
        "任务名称": task_name,
        "商品信息": {
            "商品ID": item_id,
            "商品标题": title,
            "商品链接": f"https://www.goofish.com/item?id={item_id}",
            "当前售价": price,
            "商品标签": tags or [],
            "发布时间": "2026-01-02 08:30",
        },
        "卖家信息": {"卖家昵称": f"卖家{item_id}"},
        "ai_analysis": {"analysis_source": "ai", "is_recommended": True, "reason": "ok"},
    }


MACBOOK = "MacBook Air M1 "

# 联调验收用的测试数据（A–E）以及各类边界记录。
SEED_RECORDS = [
    _record("A", "笔记本", "¥3000", MACBOOK + "16GB 内存"),
    _record("B", "苹果设备", "¥2800", MACBOOK + "16GB 内存"),
    _record("C", "笔记本", "¥2600", MACBOOK + "256GB 硬盘"),
    _record("D", "笔记本", "¥2700", MACBOOK + "16GB 内存"),
    _record("E", "笔记本", "¥3300", MACBOOK + "16GB 内存"),
    # 价格未知：有预算条件时无法确认，不计入。
    _record("F", "笔记本", "价格异常", MACBOOK + "16GB 内存"),
    # 任务名缺失的旧记录：全库搜索能找到，按任务筛选时不算。
    _record("G", "", "¥2500", MACBOOK + "16GB 内存"),
    # 规格证据的边界：硬盘容量、可升级、只写硬盘，都不能证明内存是 16GB。
    _record("H", "笔记本", "¥2500", MACBOOK + "硬盘 16GB"),
    _record("I", "笔记本", "¥2500", MACBOOK + "8GB 内存，可升级至 16GB"),
    _record("J", "笔记本", "¥2900", MACBOOK + "8GB 内存 512GB 硬盘"),
    # 「16GB+512GB」是内存 + 硬盘的常见写法。
    _record("K", "笔记本", "¥2950", MACBOOK + "16GB+512GB 国行"),
    # 其它机型：任务关键词同样是 MacBook，但商品本身不是。
    _record("L", "笔记本", "¥2000", "MacBook Pro Intel 13寸 16GB 内存"),
    # 价格刚好等于上限。
    _record("M", "笔记本", "¥3000", MACBOOK + "16G 运行内存"),
]


@pytest.fixture()
def seeded_db(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    bootstrap_sqlite_storage()
    for record in SEED_RECORDS:
        asyncio.run(save_result_record(record, record["搜索关键字"]))
    return tmp_path


def _search(condition_overrides=None, **query):
    conditions = {"task_name": None, "min_price": None, "max_price": None,
                  "include_hidden": False, "keywords": [], "specs": []}
    conditions.update(condition_overrides or {})
    result = asyncio.run(search_history_items(conditions, **query))
    return [item["item_id"] for item in result["items"]], result


MACBOOK_CONDITION = {"label": "机型 MacBook Air M1", "phrases": ["macbook air m1"]}
MEMORY_16 = {"kind": "memory", "value": 16}


def test_budget_is_inclusive_and_unknown_price_is_excluded(seeded_db):
    ids, result = _search({"max_price": 3000})
    # A(3000 刚好等于上限)、M(3000) 命中；F 价格未知不计入；E(3300) 超出。
    assert sorted(ids) == ["A", "B", "C", "D", "G", "H", "I", "J", "K", "L", "M"]
    assert result["total_items"] == len(ids)
    assert "F" not in ids and "E" not in ids

    ids, _ = _search({"min_price": 2900})
    assert sorted(ids) == ["A", "E", "J", "K", "M"]

    ids, _ = _search({"min_price": 2600, "max_price": 2800})
    assert sorted(ids) == ["B", "C", "D"]


def test_keyword_must_come_from_product_itself(seeded_db):
    # 任务名和搜索关键词都带「笔记本」，但商品不是 MacBook Air M1 的不计入。
    ids, result = _search({"keywords": [MACBOOK_CONDITION]})
    assert "L" not in ids
    assert sorted(ids) == ["A", "B", "C", "D", "E", "F", "G", "H", "I", "J", "K", "M"]
    evidence = next(item for item in result["items"] if item["item_id"] == "A")["evidence"]
    keyword_evidence = next(entry for entry in evidence if entry["condition"] == "机型 MacBook Air M1")
    assert keyword_evidence["field"] == "商品标题"
    assert "MacBook Air M1" in keyword_evidence["text"]


def test_keyword_exclude_phrase_drops_item(seeded_db):
    keyword = {"label": "机型 MacBook Air M1", "phrases": ["macbook air m1"], "exclude": ["国行"]}
    ids, _ = _search({"keywords": [keyword], "specs": [MEMORY_16]})
    assert "K" not in ids


def test_memory_requirement_needs_memory_evidence(seeded_db):
    ids, result = _search({"keywords": [MACBOOK_CONDITION], "specs": [MEMORY_16]})
    # C 只写了硬盘；H 的 16GB 是硬盘；I 是可升级至；J 是 8GB 内存。
    assert sorted(ids) == ["A", "B", "D", "E", "F", "G", "K", "M"]
    assert {"C", "H", "I", "J"}.isdisjoint(ids)

    item_a = next(item for item in result["items"] if item["item_id"] == "A")
    memory_evidence = next(entry for entry in item_a["evidence"] if entry["condition"] == "内存 16GB")
    assert "16GB 内存" in memory_evidence["text"]
    assert item_a["price"] == 3000
    assert item_a["price_display"] == "¥3000"
    assert item_a["link"] == "https://www.goofish.com/item?id=A"
    assert item_a["task_name"] == "笔记本"
    assert item_a["is_hidden"] is False


def test_storage_requirement_uses_storage_evidence(seeded_db):
    ids, _ = _search({"keywords": [MACBOOK_CONDITION], "specs": [{"kind": "storage", "value": 512}]})
    assert sorted(ids) == ["J", "K"]
    ids, _ = _search({"keywords": [MACBOOK_CONDITION], "specs": [{"kind": "storage", "value": 256}]})
    assert ids == ["C"]


def test_hidden_items_are_skipped_unless_requested(seeded_db):
    asyncio.run(update_item_status("笔记本_full_data.jsonl", "D", "hidden"))
    asyncio.run(save_result_blacklist_keywords("笔记本_full_data.jsonl", ["国行"]))

    ids, _ = _search({"keywords": [MACBOOK_CONDITION], "specs": [MEMORY_16]})
    # D 被手动隐藏，K 命中黑名单规则，默认都不显示。
    assert sorted(ids) == ["A", "B", "E", "F", "G", "M"]

    ids, result = _search(
        {"keywords": [MACBOOK_CONDITION], "specs": [MEMORY_16], "include_hidden": True}
    )
    assert sorted(ids) == ["A", "B", "D", "E", "F", "G", "K", "M"]
    by_id = {item["item_id"]: item for item in result["items"]}
    assert by_id["D"]["is_hidden"] is True and by_id["D"]["hidden_reason"] == "manual"
    assert by_id["K"]["is_hidden"] is True and by_id["K"]["hidden_reason"] == "rule"
    assert by_id["A"]["is_hidden"] is False


def test_task_filter_and_missing_task_name(seeded_db):
    ids, _ = _search({"task_name": "笔记本"})
    assert "B" not in ids and "G" not in ids
    ids, _ = _search({"task_name": "苹果设备"})
    assert ids == ["B"]
    # 全库搜索仍能找到缺少任务名的旧记录
    ids, _ = _search({"keywords": [MACBOOK_CONDITION], "specs": [MEMORY_16]})
    assert "G" in ids
    assert sorted(asyncio.run(list_history_task_names())) == ["笔记本", "苹果设备"]


def test_pagination_and_sorting(seeded_db):
    ids, result = _search({"max_price": 3000}, sort_by="price", sort_order="asc", limit=4)
    assert ids == ["L", "I", "H", "G"]  # 价格升序，同价按抓取时间倒序
    assert result["total_items"] == 11
    assert result["page"] == 1 and result["limit"] == 4

    page_result = asyncio.run(
        search_history_items(
            {"task_name": None, "min_price": None, "max_price": 3000, "include_hidden": False,
             "keywords": [], "specs": []},
            page=3, limit=4, sort_by="price", sort_order="asc",
        )
    )
    assert page_result["total_items"] == 11
    assert [item["item_id"] for item in page_result["items"]] == ["K", "M", "A"]

    ids, _ = _search(sort_by="crawl_time", sort_order="desc")
    assert ids[0] == "M"


def test_duplicate_link_keeps_single_task_source(seeded_db):
    duplicate = _record("A", "苹果设备", "¥2999", MACBOOK + "16GB 内存")
    asyncio.run(save_result_record(duplicate, "笔记本"))
    ids, _ = _search(
        {"keywords": [MACBOOK_CONDITION], "specs": [MEMORY_16], "task_name": "苹果设备"}
    )
    assert "A" not in ids


def test_missing_database_returns_empty(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("APP_DATABASE_FILE", str(tmp_path / "absent.sqlite3"))
    ids, result = _search()
    assert ids == [] and result["total_items"] == 0
    assert asyncio.run(list_history_task_names()) == []


def test_describe_conditions():
    labels = describe_conditions(
        {
            "task_name": "笔记本",
            "min_price": 1000,
            "max_price": 3000,
            "include_hidden": True,
            "keywords": [{"label": "机型 MacBook Air M1", "phrases": ["macbook air m1"], "exclude": []}],
            "specs": [{"kind": "memory", "value": 16}],
        }
    )
    assert labels == ["任务：笔记本", "价格 1000–3000 元", "内存 16GB", "机型 MacBook Air M1", "包含隐藏商品"]
    assert describe_conditions({}) == []
