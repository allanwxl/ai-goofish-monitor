"""
历史商品检索：跨结果集按条件查找已保存的商品记录（只读）。

对话找商品的数据层，检索分两步：

1. SQL 先按任务名、价格区间、可见性和在售状态缩小范围，命中关键词时再用
   FTS5 把候选压到更小；
2. 再从**商品自身的字段**里核对机型关键词与内存 / 硬盘容量，并留下命中的原文。

规格证据只取「商品信息」里的文本。任务关键词、卖家在售的其他商品、AI 分析结论
都不能证明这件商品的规格；没有写明的规格视为「无法确认」，不计入匹配。

可见性与结果页使用同一套规则（手动隐藏 / 过期 / 黑名单关键词），这里直接复用
``result_storage_service`` 里的判定，避免两个入口对「隐藏」的理解出现分歧。

FTS5 只是**加速**：它只负责把候选范围缩小，命中与否仍由 ``keyword_evidence`` /
``spec_evidence`` 在原文上精确核对。运行环境没编译 FTS5 时自动退回纯 SQL 路径。
"""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from datetime import datetime, timedelta
from typing import Any

from src.infrastructure.persistence.sqlite_connection import (
    get_database_path,
    sqlite_connection,
)
from src.services.product_search_fields import (
    SPEC_KINDS,
    fts_phrase,
    keyword_evidence,
    product_text_fields,
    spec_evidence,
    spec_label,
)
from src.services.result_storage_service import (
    _decorate_record_visibility,
    _load_blacklist_keywords_from_conn,
)


# 规格列与条件类别的对应关系，用于 SQL 阶段的容量预筛。
_SPEC_COLUMNS = {"memory": "memory_gb", "storage": "storage_gb"}

DEFAULT_SORT_BY = "price"
DEFAULT_SORT_ORDER = "asc"
SORT_OPTIONS = {
    ("price", "asc"): "price IS NULL, price ASC, crawl_time DESC, id DESC",
    ("price", "desc"): "price IS NULL, price DESC, crawl_time DESC, id DESC",
    ("crawl_time", "asc"): "crawl_time ASC, id ASC",
    ("crawl_time", "desc"): "crawl_time DESC, id DESC",
}

# 已售 / 已下架的商品在「仅看在售」下不计入；unknown 无法确认，保留。
_UNAVAILABLE_LISTING_STATUSES = ("sold", "delisted")

# 价格概览优先看近 30 天的抓取快照。
PRICE_OVERVIEW_DAYS = 30


class HistorySearchError(RuntimeError):
    """历史商品库无法读取。"""


# 保留原来的私有命名，外部若按旧名字引用不会断。
_product_text_fields = product_text_fields
_keyword_evidence = keyword_evidence
_spec_evidence = spec_evidence
_spec_label = spec_label


# ── 条件描述 ────────────────────────────────────────────────────────────


def _format_number(value: float) -> str:
    value = float(value)
    return str(int(value)) if value.is_integer() else str(value)


def _price_labels(conditions: dict) -> list[str]:
    min_price = conditions.get("min_price")
    max_price = conditions.get("max_price")
    if min_price is not None and max_price is not None:
        return [f"价格 {_format_number(min_price)}–{_format_number(max_price)} 元"]
    if max_price is not None:
        return [f"价格 ≤ {_format_number(max_price)} 元"]
    if min_price is not None:
        return [f"价格 ≥ {_format_number(min_price)} 元"]
    return []


def describe_conditions(conditions: dict) -> list[str]:
    """把检索条件转成给用户看的文字列表。"""
    return list(condition_groups(conditions).values())


def condition_groups(conditions: dict) -> dict[str, str]:
    """按「条件类别」归一化，返回 ``{分组键: 展示文字}``。

    同一个类别只有一条文字，这样前后两轮对比时「价格 ≤ 3000 元 → 价格 ≤ 3500 元」
    能识别成一次更新，而不是一删一加。
    """
    groups: dict[str, str] = {}
    if conditions.get("task_name"):
        groups["task"] = f"任务：{conditions['task_name']}"
    price_labels = _price_labels(conditions)
    if price_labels:
        groups["price"] = price_labels[0]
    for spec in conditions.get("specs") or []:
        kind = spec.get("kind")
        if kind in SPEC_KINDS and spec.get("value") is not None:
            groups[f"spec:{kind}"] = spec_label(spec)
    for keyword in conditions.get("keywords") or []:
        if keyword.get("label"):
            groups[f"keyword:{str(keyword['label']).lower()}"] = keyword["label"]
    if conditions.get("include_hidden"):
        groups["hidden"] = "包含隐藏商品"
    if conditions.get("only_available"):
        groups["available"] = "仅看在售"
    return groups


# ── 查询 ────────────────────────────────────────────────────────────────


def _single_spec_value(conditions: dict, kind: str) -> float | None:
    """同一类别只指定了一个容量时返回它；多个不同取值时不做 SQL 预筛。"""
    values = {
        round(float(spec["value"]), 3)
        for spec in conditions.get("specs") or []
        if spec.get("kind") == kind and spec.get("value") is not None
    }
    return next(iter(values)) if len(values) == 1 else None


def _build_fts_query(conditions: dict) -> str | None:
    """把关键词条件转成 FTS5 MATCH 表达式；没有可用短语时返回 None。

    只收窄候选，不负责排除：``exclude`` 写法仍由 Python 侧核对，
    短语写法也仍要回到原文截取证据。
    """
    groups: list[str] = []
    for keyword in conditions.get("keywords") or []:
        phrases = [fts_phrase(phrase) for phrase in keyword.get("phrases") or []]
        usable = [phrase for phrase in phrases if phrase]
        if usable:
            groups.append("(" + " OR ".join(usable) + ")")
    if not groups:
        return None
    return " AND ".join(groups)


def _fts_ready(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'result_items_fts'"
    ).fetchone()
    return row is not None


def _build_sql(
    conditions: dict,
    sort_by: str,
    sort_order: str,
    *,
    fts_ready: bool = False,
) -> tuple[str, list]:
    clauses: list[str] = []
    params: list = []

    if conditions.get("task_name"):
        clauses.append("task_name = ? COLLATE NOCASE")
        params.append(conditions["task_name"])
    # 价格未知时无法确认是否在预算内，所以设定了价格条件就不计入。
    if conditions.get("max_price") is not None:
        clauses.append("price IS NOT NULL AND price <= ?")
        params.append(float(conditions["max_price"]))
    if conditions.get("min_price") is not None:
        clauses.append("price IS NOT NULL AND price >= ?")
        params.append(float(conditions["min_price"]))
    if not conditions.get("include_hidden"):
        clauses.append("status = 'active'")
    if conditions.get("only_available"):
        placeholders = ", ".join("?" for _ in _UNAVAILABLE_LISTING_STATUSES)
        clauses.append(f"listing_status NOT IN ({placeholders})")
        params.extend(_UNAVAILABLE_LISTING_STATUSES)

    # 容量预筛：入库时无法确认（多配置 / 没写明）的记录 memory_gb 为 NULL，
    # 这里放行给 Python 用原文二次核对，只提前筛掉明确不符的记录。
    for kind, column in _SPEC_COLUMNS.items():
        wanted = _single_spec_value(conditions, kind)
        if wanted is not None:
            clauses.append(f"({column} IS NULL OR ABS({column} - ?) < 0.5)")
            params.append(wanted)

    if fts_ready:
        fts_query = _build_fts_query(conditions)
        if fts_query:
            clauses.append(
                "id IN (SELECT rowid FROM result_items_fts WHERE result_items_fts MATCH ?)"
            )
            params.append(fts_query)

    order = SORT_OPTIONS.get((sort_by, sort_order), SORT_OPTIONS[(DEFAULT_SORT_BY, DEFAULT_SORT_ORDER)])
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = (
        "SELECT id, result_filename, task_name, crawl_time, price, price_display, "
        "item_id, title, link, status, listing_status, is_recommended, raw_json "
        f"FROM result_items {where} ORDER BY {order}"
    )
    return sql, params


def _price_display(row, product: dict) -> str:
    return str(product.get("当前售价") or row["price_display"] or "").strip()


def _first_image(product: dict) -> str | None:
    images = product.get("商品图片列表")
    if isinstance(images, list):
        for image in images:
            if isinstance(image, str) and image.strip():
                return image.strip()
    main_image = product.get("商品主图链接")
    return main_image.strip() if isinstance(main_image, str) and main_image.strip() else None


def _build_item(row, product: dict, decorated: dict, evidence: list[dict]) -> dict:
    return {
        "item_id": str(row["item_id"] or product.get("商品ID") or ""),
        "title": str(product.get("商品标题") or row["title"] or ""),
        "link": str(product.get("商品链接") or row["link"] or ""),
        # 商品图片仅用于卡片展示，不参与规格核对。
        "image_url": str(_first_image(product) or ""),
        "price": row["price"],
        "price_display": _price_display(row, product),
        "task_name": str(row["task_name"] or ""),
        "result_filename": str(row["result_filename"] or ""),
        "crawl_time": str(row["crawl_time"] or ""),
        "seller_nickname": str(product.get("卖家昵称") or ""),
        "is_hidden": decorated.get("_effective_hidden") is True,
        "hidden_reason": decorated.get("_hidden_reason"),
        "listing_status": str(row["listing_status"] or "unknown"),
        "is_recommended": bool(row["is_recommended"]),
        "evidence": evidence,
    }


def _search_sync(
    conditions: dict,
    page: int,
    limit: int,
    sort_by: str,
    sort_order: str,
) -> dict:
    if not os.path.exists(get_database_path()):
        return {"total_items": 0, "items": [], "page": page, "limit": limit}

    include_hidden = bool(conditions.get("include_hidden"))
    specs = [spec for spec in conditions.get("specs") or [] if spec.get("kind") in SPEC_KINDS]
    keywords = [item for item in conditions.get("keywords") or [] if item.get("phrases")]

    task_name = conditions.get("task_name")
    price_labels = _price_labels(conditions)
    blacklist_cache: dict[str, list[str]] = {}
    matched: list[dict] = []

    try:
        with sqlite_connection(read_only=True) as conn:
            sql, params = _build_sql(conditions, sort_by, sort_order, fts_ready=_fts_ready(conn))
            rows = conn.execute(sql, tuple(params)).fetchall()
            for row in rows:
                filename = str(row["result_filename"])
                if filename not in blacklist_cache:
                    blacklist_cache[filename] = _load_blacklist_keywords_from_conn(conn, filename)
                try:
                    record = json.loads(str(row["raw_json"]))
                except ValueError:
                    continue
                if not isinstance(record, dict):
                    continue

                # 与结果页同一套隐藏规则：手动隐藏 / 过期 / 命中黑名单关键词。
                decorated = _decorate_record_visibility(
                    record, row["status"], blacklist_cache[filename]
                )
                if not include_hidden and decorated.get("_effective_hidden"):
                    continue

                product = record.get("商品信息") or {}
                fields = product_text_fields(product)

                keyword_hits = [keyword_evidence(fields, keyword) for keyword in keywords]
                if any(hit is None for hit in keyword_hits):
                    continue
                spec_hits = [spec_evidence(fields, spec) for spec in specs]
                if any(hit is None for hit in spec_hits):
                    continue

                evidence: list[dict] = []
                if task_name:
                    evidence.append(
                        {"condition": f"任务：{task_name}", "field": "任务名称", "text": task_name}
                    )
                for label in price_labels:
                    evidence.append(
                        {"condition": label, "field": "当前售价", "text": _price_display(row, product)}
                    )
                evidence.extend(hit for hit in keyword_hits if hit)
                evidence.extend(hit for hit in spec_hits if hit)
                matched.append(_build_item(row, product, decorated, evidence))
    except sqlite3.Error as exc:
        raise HistorySearchError(f"读取历史商品库失败: {exc}") from exc

    offset = max(page - 1, 0) * limit
    return {
        "total_items": len(matched),
        "items": matched[offset:offset + limit],
        "page": page,
        "limit": limit,
    }


def _list_task_names_sync() -> list[str]:
    """历史记录里出现过的任务名，按最近抓取时间排序。"""
    if not os.path.exists(get_database_path()):
        return []
    try:
        with sqlite_connection(read_only=True) as conn:
            rows = conn.execute(
                """
                SELECT task_name, MAX(crawl_time) AS latest_crawl_time
                FROM result_items
                WHERE task_name != ''
                GROUP BY task_name
                ORDER BY latest_crawl_time DESC
                LIMIT 300
                """
            ).fetchall()
    except sqlite3.Error as exc:
        raise HistorySearchError(f"读取历史商品库失败: {exc}") from exc
    return [str(row["task_name"]) for row in rows]


async def list_history_task_names() -> list[str]:
    return await asyncio.to_thread(_list_task_names_sync)


async def search_history_items(
    conditions: dict[str, Any],
    *,
    page: int = 1,
    limit: int = 20,
    sort_by: str = DEFAULT_SORT_BY,
    sort_order: str = DEFAULT_SORT_ORDER,
) -> dict:
    """按条件检索历史商品，返回 ``{"total_items", "items", "page", "limit"}``。"""
    return await asyncio.to_thread(
        _search_sync,
        conditions,
        max(int(page), 1),
        max(int(limit), 1),
        sort_by,
        sort_order,
    )


# ── 价格概览 ────────────────────────────────────────────────────────────


def _price_stats(prices: list[float], source: str) -> dict:
    if not prices:
        return {
            "count": 0,
            "min_price": None,
            "max_price": None,
            "median_price": None,
            "avg_price": None,
            "source": source,
        }
    ordered = sorted(prices)
    middle = len(ordered) // 2
    median = (
        ordered[middle]
        if len(ordered) % 2
        else (ordered[middle - 1] + ordered[middle]) / 2
    )
    return {
        "count": len(ordered),
        "min_price": round(ordered[0], 2),
        "max_price": round(ordered[-1], 2),
        "median_price": round(median, 2),
        "avg_price": round(sum(ordered) / len(ordered), 2),
        "source": source,
    }


def _price_overview_sync(task_name: str | None) -> dict:
    if not os.path.exists(get_database_path()):
        return _price_stats([], "none")

    cutoff = (datetime.now() - timedelta(days=PRICE_OVERVIEW_DAYS)).isoformat(timespec="seconds")
    try:
        with sqlite_connection(read_only=True) as conn:
            snapshot_sql = "SELECT price FROM price_snapshots WHERE snapshot_time >= ?"
            snapshot_params: list = [cutoff]
            if task_name:
                snapshot_sql += " AND task_name = ? COLLATE NOCASE"
                snapshot_params.append(task_name)
            prices = [
                float(row["price"])
                for row in conn.execute(snapshot_sql, tuple(snapshot_params)).fetchall()
                if row["price"] is not None
            ]
            if prices:
                return _price_stats(prices, "price_snapshots")

            # 没有近期快照时退回当前在售记录，至少能给出量级参考。
            item_sql = (
                "SELECT price FROM result_items"
                " WHERE status = 'active' AND price IS NOT NULL"
            )
            item_params: list = []
            if task_name:
                item_sql += " AND task_name = ? COLLATE NOCASE"
                item_params.append(task_name)
            prices = [
                float(row["price"])
                for row in conn.execute(item_sql, tuple(item_params)).fetchall()
                if row["price"] is not None
            ]
            return _price_stats(prices, "result_items")
    except sqlite3.Error as exc:
        raise HistorySearchError(f"读取历史商品库失败: {exc}") from exc


async def get_price_overview(task_name: str | None = None) -> dict:
    """近期价格统计，供「这类东西大概什么价位」这类问题使用。

    优先用 ``price_snapshots`` 近 30 天的抓取快照；没有快照时退回当前在售记录。
    """
    return await asyncio.to_thread(_price_overview_sync, task_name)
