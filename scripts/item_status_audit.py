"""商品在售状态证据校准工具（只读探测，不改数据库）。

对指定 / 抽样的商品同时采集三类证据并输出对照表，用于校准 itemStatus 码表
与验证「卖家列表 / 页面文案」证据的可靠性：

* 详情接口 ``mtop.taobao.idle.pc.detail`` 原始字段（itemStatus / soldCnt / itemDO）
* 卖家商品列表 ``mtop.idle.web.xyh.item.list``（在售 / 已售出分组）
* 详情页可见文案（可选，``--with-page-text``）

用法：
    python scripts/item_status_audit.py --item-ids 12345 67890
    python scripts/item_status_audit.py --keyword "MacBook Air M1" --limit 20
    python scripts/item_status_audit.py --keyword "MacBook Air M1" --limit 20 --with-page-text
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from playwright.async_api import async_playwright

from src.config import STATE_FILE
from src.infrastructure.persistence.sqlite_connection import sqlite_connection
from src.infrastructure.persistence.storage_names import build_result_filename
from src.scraper import _resolve_browser_channel, fetch_item_detail
from src.services.browser_session import create_logged_in_context
from src.services.item_status_rechecker import (
    RiskControlError,
    _extract_seller_id,
    probe_item_detail_via_mtop,
    probe_seller_items,
)
from src.services.item_status_service import classify_listing_status
from src.utils import random_sleep


def _load_sample_item_ids(keyword: str, limit: int) -> list[str]:
    filename = build_result_filename(keyword)
    with sqlite_connection() as conn:
        rows = conn.execute(
            """
            SELECT item_id FROM result_items
            WHERE result_filename = ? AND item_id IS NOT NULL AND item_id != ''
            """,
            (filename,),
        ).fetchall()
    item_ids = [str(row["item_id"]) for row in rows]
    random.shuffle(item_ids)
    return item_ids[: max(0, limit)]


def _resolve_state_file(explicit: str) -> str:
    if explicit:
        return explicit
    state_dir = os.getenv("ACCOUNT_STATE_DIR", "state").strip()
    candidates = []
    if os.path.isdir(state_dir):
        candidates = [
            str(Path(state_dir) / name)
            for name in sorted(os.listdir(state_dir))
            if name.endswith(".json")
        ]
    if os.path.exists(STATE_FILE):
        candidates.insert(0, STATE_FILE)
    if not candidates:
        raise FileNotFoundError("未找到可用的登录状态文件（state/*.json 或 xianyu_state.json）")
    return candidates[0]


def _summary_row(item_id: str, detail_json, seller_evidence, page_text: str) -> dict:
    detail = classify_listing_status(detail_json or {}, expected_item_id=item_id)
    seller_status = ""
    if seller_evidence is not None:
        seller_status = seller_evidence.status_by_item.get(item_id, "")
        if not seller_status and seller_evidence.complete:
            seller_status = "absent"
    final = classify_listing_status(
        detail_json or {},
        expected_item_id=item_id,
        seller_list_status=seller_status,
        seller_list_complete=bool(seller_evidence and seller_evidence.complete),
        page_text=page_text,
    )
    data = (detail_json or {}).get("data") if isinstance(detail_json, dict) else {}
    item_do = data.get("itemDO") if isinstance(data, dict) else None
    return {
        "item_id": item_id,
        "raw_code": detail.raw_code,
        "has_itemDO": bool(item_do),
        "soldCnt": detail.sold_cnt,
        "detail_status": detail.status,
        "probe_ok": detail.probe_ok,
        "seller_list_status": seller_status or "",
        "seller_list_complete": bool(seller_evidence and seller_evidence.complete),
        "page_text_status": final.page_text_status,
        "final_status": final.status,
        "source": final.source,
        "note": final.note,
    }


async def run_audit(args) -> int:
    item_ids = list(args.item_ids or [])
    if args.keyword:
        item_ids.extend(_load_sample_item_ids(args.keyword, args.limit))
    item_ids = list(dict.fromkeys(item_ids))
    if not item_ids:
        print("没有可审计的商品，请提供 --item-ids 或 --keyword --limit。")
        return 1

    state_file = _resolve_state_file(args.state_file)
    rows: list[dict] = []
    seller_cache = {}

    async with async_playwright() as playwright:
        browser, context = await create_logged_in_context(
            playwright, state_file, channel=_resolve_browser_channel()
        )
        try:
            page = await context.new_page()
            await page.goto(
                "https://www.goofish.com/",
                wait_until="domcontentloaded",
                timeout=30000,
            )

            for index, item_id in enumerate(item_ids, 1):
                print(f"[{index}/{len(item_ids)}] 探测 {item_id} ...")
                try:
                    detail_json = await probe_item_detail_via_mtop(page, item_id)
                    if detail_json is None:
                        detail_json = await fetch_item_detail(
                            context,
                            f"https://www.goofish.com/item?id={item_id}",
                        )
                    page_text = str((detail_json or {}).get("__page_text") or "")
                    if args.with_page_text and detail_json is not None and not page_text:
                        navigated = await fetch_item_detail(
                            context,
                            f"https://www.goofish.com/item?id={item_id}",
                        )
                        page_text = str((navigated or {}).get("__page_text") or "")

                    seller_evidence = None
                    seller_id = _extract_seller_id(detail_json)
                    if seller_id:
                        if seller_id not in seller_cache:
                            seller_cache[seller_id] = await probe_seller_items(
                                page, seller_id
                            )
                        seller_evidence = seller_cache[seller_id]

                    row = _summary_row(item_id, detail_json, seller_evidence, page_text)
                    rows.append(row)
                    print(
                        f"    code={row['raw_code']} itemDO={row['has_itemDO']} "
                        f"detail={row['detail_status']} seller={row['seller_list_status'] or '-'} "
                        f"page={row['page_text_status'] or '-'} => {row['final_status']} "
                        f"({row['source']})"
                    )
                except RiskControlError as exc:
                    print(f"触发反爬验证，提前结束审计：{exc}")
                    break
                except Exception as exc:
                    print(f"    探测失败：{exc}")

                if index < len(item_ids):
                    await random_sleep(1, 2.5)
        finally:
            await browser.close()

    print("\n===== 对照结果 =====")
    print(json.dumps(rows, ensure_ascii=False, indent=2))
    code_distribution = Counter(
        (row["raw_code"], row["detail_status"], row["final_status"]) for row in rows
    )
    print("\n===== 分布（raw_code, detail_status, final_status）=====")
    for key, count in code_distribution.most_common():
        print(f"{key}: {count}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="商品在售状态证据校准工具")
    parser.add_argument("--item-ids", nargs="+", default=[], help="要探测的商品 ID")
    parser.add_argument("--keyword", default="", help="按结果文件名关键词抽样")
    parser.add_argument("--limit", type=int, default=20, help="抽样数量")
    parser.add_argument("--state-file", default="", help="登录状态文件路径")
    parser.add_argument(
        "--with-page-text",
        action="store_true",
        help="额外打开详情页提取可见文案",
    )
    args = parser.parse_args()
    return asyncio.run(run_audit(args))


if __name__ == "__main__":
    raise SystemExit(main())
