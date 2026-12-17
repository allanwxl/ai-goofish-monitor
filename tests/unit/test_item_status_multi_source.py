"""多来源证据判定（详情接口 + 卖家商品列表 + 页面文案）测试。"""

import asyncio
import json

from src.infrastructure.persistence.sqlite_connection import sqlite_connection
from src.services.item_status_rechecker import (
    SellerItemsEvidence,
    probe_seller_items,
    run_status_recheck,
)
from src.services.item_status_service import (
    LISTING_STATUS_ACTIVE,
    LISTING_STATUS_DELISTED,
    LISTING_STATUS_SOLD,
    LISTING_STATUS_UNKNOWN,
    classify_listing_status,
)
from src.services.result_storage_service import save_result_record


def _detail(item_do=None, ret="SUCCESS::调用成功", seller_id=None):
    payload = {"ret": [ret], "data": {}}
    if item_do is not None:
        payload["data"]["itemDO"] = item_do
    if seller_id is not None:
        payload["data"]["sellerDO"] = {"sellerId": seller_id}
    return payload


# ── 分类层：卖家列表证据优先于详情接口的 itemStatus=0 ──────────────────


def test_seller_sold_overrides_detail_active():
    info = classify_listing_status(
        _detail({"itemId": "1001", "itemStatus": 0, "soldPrice": "3000"}),
        expected_item_id="1001",
        seller_list_status="sold",
        seller_list_complete=True,
    )
    assert info.status == LISTING_STATUS_SOLD
    assert info.source == "seller_list"
    assert "证据冲突" in info.note


def test_seller_active_confirms_active():
    info = classify_listing_status(
        _detail({"itemId": "1002", "itemStatus": 0}),
        expected_item_id="1002",
        seller_list_status="active",
        seller_list_complete=True,
    )
    assert info.status == LISTING_STATUS_ACTIVE
    assert info.source == "seller_list"


def test_seller_absent_complete_marks_delisted():
    info = classify_listing_status(
        _detail({"itemId": "1003", "itemStatus": 0}),
        expected_item_id="1003",
        seller_list_status="absent",
        seller_list_complete=True,
    )
    assert info.status == LISTING_STATUS_DELISTED
    assert info.source == "seller_list"


def test_seller_absent_incomplete_is_ignored():
    info = classify_listing_status(
        _detail({"itemId": "1004", "itemStatus": 0}),
        expected_item_id="1004",
        seller_list_status="absent",
        seller_list_complete=False,
    )
    assert info.status == LISTING_STATUS_ACTIVE
    assert info.source == "detail_api"


def test_page_text_overrides_stale_detail_code():
    sold = classify_listing_status(
        _detail({"itemId": "1005", "itemStatus": 0}),
        expected_item_id="1005",
        page_text="浏览 12 · 想要 3\n已售出",
    )
    assert sold.status == LISTING_STATUS_SOLD
    assert sold.source == "page_text"

    delisted = classify_listing_status(
        _detail({"itemId": "1006", "itemStatus": 0}),
        expected_item_id="1006",
        page_text="很遗憾，宝贝已下架",
    )
    assert delisted.status == LISTING_STATUS_DELISTED
    assert delisted.source == "page_text"


def test_probe_failure_still_never_changes_status():
    info = classify_listing_status(
        _detail(None, ret="FAIL_SYS_SESSION_EXPIRED::Session过期"),
        expected_item_id="1007",
        seller_list_status="sold",
        seller_list_complete=True,
    )
    assert info.probe_ok is False
    assert info.status == LISTING_STATUS_UNKNOWN


def test_unknown_code_without_seller_evidence_stays_unknown():
    info = classify_listing_status(
        _detail({"itemId": "1008", "itemStatus": 42}),
        expected_item_id="1008",
    )
    assert info.status == LISTING_STATUS_UNKNOWN


# ── 探测层：卖家商品列表解析 ──────────────────────────────────────────


class _FakeSellerPage:
    def __init__(self):
        self.calls = []

    async def evaluate(self, script, payload):
        request = payload or {}
        data = request.get("data") or {}
        self.calls.append(data)
        if data.get("needGroupInfo"):
            return {
                "ret": ["SUCCESS::调用成功"],
                "data": {
                    "groups": [
                        {"groupId": 1, "groupName": "在售", "groupType": 0},
                        {"groupId": 2, "groupName": "已售出", "groupType": 1},
                    ],
                    "cardList": [
                        {"cardData": {"id": "A1", "itemStatus": 0}},
                    ],
                    "nextPage": False,
                },
            }
        if data.get("groupId") == 2:
            return {
                "ret": ["SUCCESS::调用成功"],
                "data": {
                    "cardList": [{"cardData": {"id": "B1", "itemStatus": 1}}],
                    "nextPage": False,
                },
            }
        return {
            "ret": ["SUCCESS::调用成功"],
            "data": {
                "cardList": [{"cardData": {"id": "A1", "itemStatus": 0}}],
                "nextPage": False,
            },
        }


def test_probe_seller_items_maps_active_and_sold_groups():
    page = _FakeSellerPage()
    evidence = asyncio.run(probe_seller_items(page, "seller-1"))
    assert evidence is not None
    assert evidence.status_by_item.get("A1") == LISTING_STATUS_ACTIVE
    assert evidence.status_by_item.get("B1") == LISTING_STATUS_SOLD
    assert evidence.complete is True


# ── 巡检编排：同一卖家列表只查一次 ──────────────────────────────────


def _save_item(item_id: str, *, keyword: str = "demo"):
    return asyncio.run(
        save_result_record(
            {
                "爬取时间": "2026-01-01T10:00:00",
                "搜索关键字": keyword,
                "任务名称": "Demo 任务",
                "商品信息": {
                    "商品ID": item_id,
                    "商品标题": f"Demo {item_id}",
                    "商品链接": f"https://www.goofish.com/item?id={item_id}",
                    "当前售价": "¥1000",
                },
                "卖家信息": {"卖家昵称": "卖家A"},
                "ai_analysis": {"analysis_source": "ai", "is_recommended": True},
            },
            keyword,
        )
    )


async def _no_sleep(min_seconds, max_seconds):
    return None


class _FakeAnyPage:
    async def goto(self, *args, **kwargs):
        return None

    async def evaluate(self, *args, **kwargs):
        return None


def test_seller_list_cached_per_seller_and_sold_overrides_active(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _save_item("9001")
    _save_item("9002")

    async def fake_fetch_detail(context, url):
        item_id = url.rsplit("id=", 1)[-1]
        return _detail(
            {"itemId": item_id, "itemStatus": 0},
            seller_id="seller-1",
        )

    calls = {"count": 0}

    async def fake_seller_items(page, seller_id, **kwargs):
        calls["count"] += 1
        return SellerItemsEvidence(
            seller_id=seller_id,
            status_by_item={"9001": LISTING_STATUS_ACTIVE, "9002": LISTING_STATUS_SOLD},
            complete=True,
        )

    summary = asyncio.run(
        run_status_recheck(
            context=None,
            page=_FakeAnyPage(),
            keyword="demo",
            result_filename="demo_full_data.jsonl",
            run_id="run-1",
            fetch_detail=fake_fetch_detail,
            fetch_seller_items=fake_seller_items,
            sleep=_no_sleep,
            limit=20,
            interval_hours=24,
            max_seconds=60,
            probe_mode="navigate",
        )
    )

    assert summary["checked"] == 2
    assert summary["sold"] == 1
    assert calls["count"] == 1

    with sqlite_connection() as conn:
        rows = {
            row["item_id"]: row["listing_status"]
            for row in conn.execute(
                "SELECT item_id, listing_status FROM result_items WHERE item_id IN ('9001','9002')"
            )
        }
    assert rows["9001"] == LISTING_STATUS_ACTIVE
    assert rows["9002"] == LISTING_STATUS_SOLD


# ── 新商品入库初始状态 ──────────────────────────────────────────────


def test_save_result_record_persists_initial_listing_status(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    record = {
        "爬取时间": "2026-01-01T10:00:00",
        "搜索关键字": "demo",
        "任务名称": "Demo 任务",
        "商品信息": {
            "商品ID": "7001",
            "商品标题": "Demo 7001",
            "商品链接": "https://www.goofish.com/item?id=7001",
            "当前售价": "¥1000",
        },
        "卖家信息": {"卖家昵称": "卖家A"},
        "ai_analysis": {"analysis_source": "ai", "is_recommended": True},
        "_listing_status": {
            "status": "active",
            "checked_at": "2026-01-01T10:00:01",
            "source": "detail_api",
            "raw_code": 0,
        },
    }
    asyncio.run(save_result_record(record, "demo"))
    with sqlite_connection() as conn:
        row = conn.execute(
            "SELECT listing_status, status_checked_at, status_source, status_raw_code, raw_json "
            "FROM result_items WHERE item_id = '7001'"
        ).fetchone()
    assert row["listing_status"] == "active"
    assert row["status_source"] == "detail_api"
    assert row["status_raw_code"] == 0
    assert row["status_checked_at"] == "2026-01-01T10:00:01"
    assert "_listing_status" not in json.loads(row["raw_json"])
