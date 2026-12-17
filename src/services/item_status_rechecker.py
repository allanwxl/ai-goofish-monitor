"""
商品在售状态巡检编排。

每次任务执行结束后，对结果集里「未终结」的记录轮询复核一次在售状态
（是否已售 / 已下架），并记录成交价。

风控约束（这些接口和主抓取共用同一个账号，任何一次异常都可能触发验证）：

* 单次运行有复核条数上限与时间预算
* 串行请求 + 随机间隔 + 周期性长休
* 探测失败只更新复核时间，绝不改写业务状态
* 遇到反爬验证立即结束巡检，不影响主任务
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Awaitable, Callable, Optional

from src.services.item_status_service import (
    LISTING_STATUS_ACTIVE,
    LISTING_STATUS_DELISTED,
    LISTING_STATUS_SOLD,
    apply_listing_status,
    classify_listing_status,
)
from src.services.price_history_service import load_price_snapshots
from src.services.result_storage_service import (
    load_status_recheck_queue,
    mark_item_status_check_failed,
)
from src.utils import log_time, random_sleep

DetailFetcher = Callable[..., Awaitable[Optional[dict]]]
Sleeper = Callable[[float, float], Awaitable[None]]


class RiskControlError(RuntimeError):
    """巡检探测触发了闲鱼反爬验证，必须立即结束本轮巡检。"""


@dataclass
class SellerItemsEvidence:
    """卖家商品列表（在售 / 已售分组）的探测结果。"""

    seller_id: str
    status_by_item: dict[str, str] = field(default_factory=dict)
    # True 表示在售/已售两个分组都完整翻完了，此时「列表里没有」才可作为下架证据
    complete: bool = False
    note: str = ""


def _env_flag(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "y", "on"}


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return default


def get_status_check_settings() -> dict:
    """读取巡检相关配置。"""
    return {
        "enabled": _env_flag("ITEM_STATUS_CHECK_ENABLED", True),
        "limit": max(0, _env_int("ITEM_STATUS_RECHECK_LIMIT", 20)),
        "interval_hours": max(0, _env_int("ITEM_STATUS_RECHECK_INTERVAL_HOURS", 24)),
        "max_seconds": max(0, _env_int("ITEM_STATUS_RECHECK_MAX_SECONDS", 300)),
        "probe_mode": (os.getenv("ITEM_STATUS_PROBE_MODE") or "auto").strip().lower(),
        "seller_list_enabled": _env_flag("ITEM_STATUS_SELLER_LIST_ENABLED", True),
        "seller_list_max_pages": max(
            1, _env_int("ITEM_STATUS_SELLER_LIST_MAX_PAGES", 3)
        ),
    }


MTOP_DETAIL_REQUEST_SCRIPT = """
async (itemId) => {
  if (!window.lib || !window.lib.mtop || typeof window.lib.mtop.request !== 'function') {
    return { __unavailable: true };
  }
  const payload = await new Promise((resolve) => {
    let settled = false;
    const timer = setTimeout(() => {
      if (!settled) { settled = true; resolve({ __timeout: true }); }
    }, 20000);
    const finish = (value) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      resolve(value);
    };
    try {
      window.lib.mtop.request(
        {
          api: 'mtop.taobao.idle.pc.detail',
          data: { itemId: String(itemId) },
          type: 'POST',
          v: '1.0',
          dataType: 'json',
          needLogin: false,
          needLoginPC: false,
          sessionOption: 'AutoLoginOnly',
          ecode: 0
        },
        (res) => finish(res)
      );
    } catch (err) {
      finish({ __error: String(err) });
    }
  });
  return payload;
}
"""


async def probe_item_detail_via_mtop(page, item_id: str) -> Optional[dict]:
    """在已登录页面里直调详情接口，不新开页面。

    返回详情接口的 JSON；mtop 不可用时返回 ``None``（调用方决定是否降级）。
    """
    try:
        payload = await page.evaluate(MTOP_DETAIL_REQUEST_SCRIPT, item_id)
    except Exception as exc:
        log_time(f"   [状态巡检] mtop 探测异常: {exc}")
        return None

    if not isinstance(payload, dict):
        return None
    if payload.get("__unavailable"):
        return None
    if payload.get("__timeout"):
        log_time("   [状态巡检] mtop 探测超时。")
        return None
    if payload.get("__error"):
        log_time(f"   [状态巡检] mtop 探测报错: {payload.get('__error')}")
        return None
    return payload


SELLER_ITEM_LIST_API = "mtop.idle.web.xyh.item.list"

MTOP_GENERIC_REQUEST_SCRIPT = """
async (request) => {
  if (!window.lib || !window.lib.mtop || typeof window.lib.mtop.request !== 'function') {
    return { __unavailable: true };
  }
  const payload = request || {};
  return await new Promise((resolve) => {
    let settled = false;
    const timer = setTimeout(() => {
      if (!settled) { settled = true; resolve({ __timeout: true }); }
    }, 20000);
    const finish = (value) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      resolve(value);
    };
    try {
      window.lib.mtop.request(
        {
          api: payload.api,
          data: payload.data || {},
          type: 'POST',
          v: '1.0',
          dataType: 'json',
          needLogin: false,
          needLoginPC: false,
          sessionOption: 'AutoLoginOnly',
          ecode: 0
        },
        (res) => finish(res)
      );
    } catch (err) {
      finish({ __error: String(err) });
    }
  });
}
"""


async def _mtop_request(page, api: str, data: dict) -> Optional[dict]:
    """在已登录页面里发起一次 mtop 请求，失败返回 None。"""
    try:
        payload = await page.evaluate(
            MTOP_GENERIC_REQUEST_SCRIPT, {"api": api, "data": data}
        )
    except Exception as exc:
        log_time(f"   [状态巡检] {api} 请求异常: {exc}")
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("__unavailable"):
        return None
    if payload.get("__timeout"):
        log_time(f"   [状态巡检] {api} 请求超时。")
        return None
    if payload.get("__error"):
        log_time(f"   [状态巡检] {api} 请求报错: {payload.get('__error')}")
        return None
    return payload


def _mtop_ret_text(payload: dict) -> str:
    ret = payload.get("ret") or []
    if isinstance(ret, (list, tuple)) and ret:
        return str(ret[0])
    return ""


def _mtop_is_success(payload: dict) -> bool:
    ret_text = _mtop_ret_text(payload)
    if "FAIL_SYS_USER_VALIDATE" in ret_text or "RGV587_ERROR" in ret_text:
        raise RiskControlError(ret_text)
    return ret_text.startswith("SUCCESS")


def _find_seller_groups(payload: dict) -> list[dict]:
    """从卖家商品列表响应里找出分组信息（在售 / 已售出）。"""
    data = payload.get("data")
    best: list[dict] = []

    def walk(node, depth: int) -> None:
        nonlocal best
        if depth > 4:
            return
        if isinstance(node, dict):
            for value in node.values():
                if isinstance(value, list):
                    group_like = [
                        entry
                        for entry in value
                        if isinstance(entry, dict)
                        and ("groupId" in entry or "groupType" in entry or "groupName" in entry)
                    ]
                    if len(group_like) > len(best):
                        best = group_like
                elif isinstance(value, dict):
                    walk(value, depth + 1)
        elif isinstance(node, list):
            for entry in node:
                walk(entry, depth + 1)

    walk(data, 0)
    return best


def _group_status(group: dict) -> str:
    """把卖家列表分组映射成 active / sold / delisted / 空。"""
    name = str(group.get("groupName") or group.get("name") or "")
    raw_type = group.get("groupType")
    try:
        group_type = int(raw_type) if raw_type is not None else None
    except (TypeError, ValueError):
        group_type = None
    if group_type == 1 or "已售" in name:
        return LISTING_STATUS_SOLD
    if group_type == 0 or "在售" in name:
        return LISTING_STATUS_ACTIVE
    if "下架" in name or "失效" in name:
        return LISTING_STATUS_DELISTED
    return ""


def _extract_seller_cards(payload: dict) -> list[tuple[str, dict]]:
    """从卖家商品列表响应里取出 (item_id, cardData)。"""
    data = payload.get("data") or {}
    if not isinstance(data, dict):
        return []
    cards = (
        data.get("cardList")
        or data.get("items")
        or data.get("list")
        or []
    )
    results: list[tuple[str, dict]] = []
    for card in cards:
        if not isinstance(card, dict):
            continue
        card_data = card.get("cardData") if isinstance(card.get("cardData"), dict) else card
        item_id = str(
            card_data.get("id")
            or card_data.get("itemId")
            or card_data.get("item_id")
            or ""
        ).strip()
        if item_id:
            results.append((item_id, card_data))
    return results


def _card_status(card_data: dict) -> str:
    """没有分组信息时按 cardData.itemStatus 兜底（0=在售, 1=已售）。"""
    raw = card_data.get("itemStatus")
    try:
        code = int(raw)
    except (TypeError, ValueError):
        return ""
    if code == 0:
        return LISTING_STATUS_ACTIVE
    if code == 1:
        return LISTING_STATUS_SOLD
    return ""


def _has_next_seller_page(data: dict, card_count: int, page_size: int) -> bool:
    if not isinstance(data, dict):
        return False
    for key in ("nextPage", "hasNext", "hasNextPage"):
        if key in data:
            return bool(data.get(key))
    return card_count >= page_size


async def _fetch_seller_group_items(
    page,
    seller_id: str,
    group: Optional[dict],
    fallback_status: str,
    *,
    page_size: int,
    max_pages: int,
) -> tuple[dict[str, str], bool]:
    """翻完一个分组（在售 / 已售出）的商品列表，返回 (item_id->状态, 是否翻完)。"""
    items: dict[str, str] = {}
    base_data: dict[str, Any] = {
        "needGroupInfo": False,
        "userId": str(seller_id),
        "pageSize": page_size,
    }
    if group:
        for key in ("groupId", "groupName", "defaultGroup", "groupType", "groupSortId"):
            if group.get(key) is not None:
                base_data[key] = group[key]

    exhausted = False
    for page_number in range(1, max_pages + 1):
        data = dict(base_data)
        data["pageNumber"] = page_number
        payload = await _mtop_request(page, SELLER_ITEM_LIST_API, data)
        if payload is None or not _mtop_is_success(payload):
            return items, False
        cards = _extract_seller_cards(payload)
        for item_id, card_data in cards:
            status = fallback_status or _card_status(card_data)
            if status:
                items[item_id] = status
        response_data = payload.get("data") or {}
        if not _has_next_seller_page(response_data, len(cards), page_size):
            exhausted = True
            break
    return items, exhausted


async def probe_seller_items(
    page,
    seller_id: str,
    *,
    page_size: int = 30,
    max_pages: int = 3,
) -> Optional[SellerItemsEvidence]:
    """查询卖家商品列表（在售 / 已售出分组），为状态判定提供第二证据源。

    返回 ``None`` 表示列表不可用（调用方只能退回详情接口证据）。
    触发反爬验证时抛 :class:`RiskControlError`。
    """
    seller_id = str(seller_id or "").strip()
    if page is None or not seller_id or not hasattr(page, "evaluate"):
        return None

    base_data = {
        "needGroupInfo": True,
        "pageNumber": 1,
        "userId": seller_id,
        "pageSize": page_size,
    }
    payload = await _mtop_request(page, SELLER_ITEM_LIST_API, base_data)
    if payload is None or not _mtop_is_success(payload):
        return None

    groups = _find_seller_groups(payload)
    active_group = next(
        (g for g in groups if _group_status(g) == LISTING_STATUS_ACTIVE), None
    )
    sold_group = next(
        (g for g in groups if _group_status(g) == LISTING_STATUS_SOLD), None
    )

    status_by_item: dict[str, str] = {}
    for item_id, card_data in _extract_seller_cards(payload):
        status = _card_status(card_data) or LISTING_STATUS_ACTIVE
        status_by_item[item_id] = status

    active_items, active_complete = await _fetch_seller_group_items(
        page,
        seller_id,
        active_group,
        LISTING_STATUS_ACTIVE,
        page_size=page_size,
        max_pages=max_pages,
    )
    status_by_item.update(active_items)

    if sold_group is not None:
        sold_items, sold_complete = await _fetch_seller_group_items(
            page,
            seller_id,
            sold_group,
            LISTING_STATUS_SOLD,
            page_size=page_size,
            max_pages=max_pages,
        )
    else:
        sold_items, sold_complete = {}, bool(groups)
    for item_id, status in sold_items.items():
        # 已售分组优先：同一商品不会同时在两个分组，但存在时以已售为准
        status_by_item[item_id] = status

    complete = bool(groups) and active_complete and sold_complete and bool(status_by_item)
    note = (
        f"seller_list: active={sum(1 for v in status_by_item.values() if v == 'active')}, "
        f"sold={sum(1 for v in status_by_item.values() if v == 'sold')}, "
        f"complete={complete}"
    )
    return SellerItemsEvidence(
        seller_id=seller_id,
        status_by_item=status_by_item,
        complete=complete,
        note=note,
    )


def _extract_seller_id(detail_json: Optional[dict]) -> str:
    if not isinstance(detail_json, dict):
        return ""
    data = detail_json.get("data")
    if not isinstance(data, dict):
        return ""
    seller = data.get("sellerDO")
    if isinstance(seller, dict):
        seller_id = str(seller.get("sellerId") or "").strip()
        if seller_id:
            return seller_id
    item_do = data.get("itemDO")
    if isinstance(item_do, dict):
        seller_id = str(
            item_do.get("sellerId") or item_do.get("userId") or ""
        ).strip()
        if seller_id:
            return seller_id
    return ""


def build_last_listing_prices(keyword: str) -> dict[str, float]:
    """按 item_id 汇总最后一次看到的挂牌价，用作成交价回退口径。"""
    prices: dict[str, float] = {}
    for snapshot in load_price_snapshots(keyword):
        item_id = str(snapshot.get("item_id") or "").strip()
        price = snapshot.get("price")
        if not item_id or price is None:
            continue
        try:
            prices[item_id] = float(price)
        except (TypeError, ValueError):
            continue
    return prices


async def run_status_recheck(
    *,
    context,
    page,
    keyword: str,
    result_filename: str,
    run_id: str,
    fetch_detail: Optional[DetailFetcher] = None,
    sleep: Optional[Sleeper] = None,
    limit: Optional[int] = None,
    interval_hours: Optional[int] = None,
    max_seconds: Optional[int] = None,
    probe_mode: Optional[str] = None,
    seen_item_ids: Optional[set[str]] = None,
    fetch_seller_items: Optional[
        Callable[..., Awaitable[Optional[SellerItemsEvidence]]]
    ] = None,
) -> dict:
    """复核一批记录的商品在售状态。

    ``fetch_detail`` 与 ``sleep`` 可注入，便于在没有浏览器的环境下测试。
    """
    settings = get_status_check_settings()
    effective_limit = settings["limit"] if limit is None else limit
    effective_interval = (
        settings["interval_hours"] if interval_hours is None else interval_hours
    )
    effective_budget = settings["max_seconds"] if max_seconds is None else max_seconds
    effective_mode = (probe_mode or settings["probe_mode"] or "auto").lower()
    sleeper = sleep or random_sleep

    summary = {
        "checked": 0,
        "sold": 0,
        "delisted": 0,
        "unchanged": 0,
        "failed": 0,
        "skipped": 0,
        "stopped_reason": "",
    }

    if effective_limit <= 0:
        summary["stopped_reason"] = "limit_disabled"
        return summary

    queue = load_status_recheck_queue(
        result_filename,
        limit=effective_limit,
        interval_hours=effective_interval,
        seen_item_ids=seen_item_ids,
    )
    if not queue:
        summary["stopped_reason"] = "empty_queue"
        return summary

    last_prices = build_last_listing_prices(keyword)
    deadline = time.monotonic() + effective_budget if effective_budget > 0 else None
    seller_fetcher = fetch_seller_items or probe_seller_items
    seller_cache: dict[str, Optional[SellerItemsEvidence]] = {}
    seller_enabled = bool(settings.get("seller_list_enabled"))
    seller_max_pages = int(settings.get("seller_list_max_pages") or 3)

    log_time(
        f"[状态巡检] 本轮待复核 {len(queue)} 条记录"
        f"（模式 {effective_mode}，上限 {effective_limit} 条）。"
    )

    for index, item in enumerate(queue):
        if deadline is not None and time.monotonic() > deadline:
            summary["stopped_reason"] = "time_budget_exceeded"
            log_time("[状态巡检] 已达时间预算，剩余记录留到下轮复核。")
            break

        item_id = item["item_id"]
        detected_at = datetime.now().isoformat()
        detail_json: Optional[dict] = None
        try:
            detail_json = await _probe_one(
                context=context,
                page=page,
                item=item,
                probe_mode=effective_mode,
                fetch_detail=fetch_detail,
            )
        except Exception as exc:
            if type(exc).__name__ == "RiskControlError":
                summary["stopped_reason"] = "risk_control"
                log_time(f"[状态巡检] 触发反爬验证，结束本轮巡检：{exc}")
                break
            log_time(f"[状态巡检] 探测 {item_id} 失败: {exc}")

        if detail_json is None:
            summary["failed"] += 1
            mark_item_status_check_failed(
                result_filename,
                item_id,
                status_checked_at=detected_at,
            )
            continue

        seller_status = ""
        seller_complete = False
        if seller_enabled and page is not None and isinstance(detail_json, dict):
            seller_id = _extract_seller_id(detail_json)
            if seller_id:
                if seller_id not in seller_cache:
                    try:
                        seller_cache[seller_id] = await seller_fetcher(
                            page,
                            seller_id,
                            page_size=30,
                            max_pages=seller_max_pages,
                        )
                    except Exception as exc:
                        if type(exc).__name__ == "RiskControlError":
                            summary["stopped_reason"] = "risk_control"
                            log_time(
                                f"[状态巡检] 卖家列表探测触发反爬验证，结束本轮巡检：{exc}"
                            )
                            break
                        log_time(
                            f"[状态巡检] 查询卖家 {seller_id} 商品列表失败: {exc}"
                        )
                        seller_cache[seller_id] = None
                evidence = seller_cache.get(seller_id)
                if evidence is not None:
                    present_status = evidence.status_by_item.get(item_id)
                    if present_status:
                        seller_status = present_status
                    elif evidence.complete:
                        seller_status = "absent"
                    seller_complete = evidence.complete

        try:
            info = classify_listing_status(
                detail_json,
                expected_item_id=item_id,
                seller_list_status=seller_status,
                seller_list_complete=seller_complete,
                page_text=str(detail_json.get("__page_text") or ""),
            )
        except Exception as exc:
            summary["failed"] += 1
            log_time(f"[状态巡检] 解析 {item_id} 响应失败: {exc}")
            mark_item_status_check_failed(
                result_filename,
                item_id,
                status_checked_at=detected_at,
            )
            continue

        # 探测失败（接口级失败 / 返回了别的商品）不是业务结论，绝不改写状态
        if not info.probe_ok:
            summary["failed"] += 1
            log_time(
                f"[状态巡检] {item_id} 探测失败（{info.note or info.source}），保持原状态。"
            )
            mark_item_status_check_failed(
                result_filename,
                item_id,
                status_checked_at=detected_at,
            )
            continue

        try:
            outcome = apply_listing_status(
                result_filename,
                item_id,
                info,
                run_id=run_id,
                last_listing_price=last_prices.get(item_id),
                detail_json=json.dumps(detail_json, ensure_ascii=False)[:2000],
                detected_at=detected_at,
            )
        except Exception as exc:
            summary["failed"] += 1
            log_time(f"[状态巡检] 写入 {item_id} 状态失败: {exc}")
            mark_item_status_check_failed(
                result_filename,
                item_id,
                status_checked_at=detected_at,
            )
            continue

        summary["checked"] += 1
        if outcome.get("pending_confirmation"):
            summary["skipped"] += 1
            log_time(
                f"[状态巡检] {item_id} 疑似已下架，等待二次确认"
                f"（{outcome.get('streak')} 次）。"
            )
        elif outcome.get("status") == LISTING_STATUS_SOLD:
            summary["sold"] += 1
            log_time(
                f"[状态巡检] {item_id} 已售，成交价 {outcome.get('sold_price_display')}"
                f"（{outcome.get('sold_price_source')}）。"
            )
        elif outcome.get("status") == LISTING_STATUS_DELISTED:
            summary["delisted"] += 1
            log_time(f"[状态巡检] {item_id} 已下架。")
        else:
            summary["unchanged"] += 1

        if index + 1 < len(queue):
            await sleeper(1, 2.5)
            if (index + 1) % 10 == 0:
                await sleeper(8, 15)

    return summary


async def _probe_one(
    *,
    context,
    page,
    item: dict,
    probe_mode: str,
    fetch_detail: Optional[DetailFetcher],
) -> Optional[dict]:
    item_id = item["item_id"]
    if probe_mode in {"mtop", "auto"}:
        payload = await probe_item_detail_via_mtop(page, item_id)
        if payload is not None:
            return payload
        if probe_mode == "mtop":
            return None

    if fetch_detail is None:
        return None
    url = item.get("link") or f"https://www.goofish.com/item?id={item_id}"
    return await fetch_detail(context, url)
