"""
历史商品检索：跨结果集按条件查找已保存的商品记录（只读）。

对话找商品的数据层，检索分两步：

1. SQL 先按任务名、价格区间和可见性缩小范围；
2. 再从**商品自身的字段**里核对机型关键词与内存 / 硬盘容量，并留下命中的原文。

规格证据只取「商品信息」里的文本。任务关键词、卖家在售的其他商品、AI 分析结论
都不能证明这件商品的规格；没有写明的规格视为「无法确认」，不计入匹配。

可见性与结果页使用同一套规则（手动隐藏 / 过期 / 黑名单关键词），这里直接复用
``result_storage_service`` 里的判定，避免两个入口对「隐藏」的理解出现分歧。
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
from typing import Any

from src.infrastructure.persistence.sqlite_connection import (
    get_database_path,
    sqlite_connection,
)
from src.keyword_rule_engine import normalize_text
from src.services.result_storage_service import (
    _decorate_record_visibility,
    _load_blacklist_keywords_from_conn,
)


# 支持核对的规格类型，以及面向用户的名称。
SPEC_KINDS = {"memory": "内存", "storage": "硬盘"}

DEFAULT_SORT_BY = "price"
DEFAULT_SORT_ORDER = "asc"
SORT_OPTIONS = {
    ("price", "asc"): "price IS NULL, price ASC, crawl_time DESC, id DESC",
    ("price", "desc"): "price IS NULL, price DESC, crawl_time DESC, id DESC",
    ("crawl_time", "asc"): "crawl_time ASC, id ASC",
    ("crawl_time", "desc"): "crawl_time DESC, id DESC",
}

# 商品信息里不参与规格核对的字段：链接、图片、ID、卖家昵称都不是商品描述。
_SKIPPED_PRODUCT_KEYS = re.compile(r"链接|图片|ID$")

# 容量写法：16GB / 16G / 1T / 1TB。前面不能紧跟字母数字，避免切到型号串。
_CAPACITY_PATTERN = re.compile(
    r"(?<![a-z0-9.])(?P<value>\d{1,5}(?:\.\d+)?)\s*(?P<unit>tb|t|gb|g)(?![a-z])",
    re.IGNORECASE,
)

# 「16+512G」「16GB+512GB」这类内存 + 硬盘的合并写法。
_COMBINED_CAPACITY_PATTERN = re.compile(
    r"(?<![a-z0-9.])(?P<first>\d{1,5})\s*(?:gb|g)?\s*\+\s*"
    r"(?P<second>\d{1,5})\s*(?P<unit>tb|t|gb|g)?(?![a-z])",
    re.IGNORECASE,
)

# 容量前面的限定词：说明这个数字不是机器当前的配置。
_UPGRADE_MARKER_PATTERN = re.compile(
    r"可升级|可扩容|可扩展|升级到|升级至|扩容到|扩容至|扩展到|扩展至|"
    r"最大支持|最高支持|最多支持|支持扩展|支持升级"
)

# 规格类别词，长词在前，保证「运行内存」不会被当成普通的「内存」截断。
_CATEGORY_WORD_PATTERN = re.compile(
    r"(?P<memory>运行内存|统一内存|内存|运存)"
    r"|(?P<storage>硬盘|存储|固态|磁盘|闪存)"
    r"|(?P<ascii>(?<![a-z0-9])(?:ram|rom|ssd)(?![a-z0-9]))",
    re.IGNORECASE,
)
_ASCII_CATEGORY_KINDS = {"ram": "memory", "rom": "storage", "ssd": "storage"}

# 类别词与容量数字之间允许出现的连接符。
_CONNECTOR_PATTERN = re.compile(r"[\s:：\-—为的]*")

# 容量与类别词之间允许的最大距离（字符）。
_CATEGORY_LOOKBEHIND = 10
_CATEGORY_LOOKAHEAD = 8
# 命中原文前后各保留的字符数。
_EVIDENCE_CONTEXT = 10

# 纯英数字短语按完整词匹配，和关键词规则引擎一致，避免「m1」命中「m1a」。
_ASCII_PHRASE_PATTERN = re.compile(r"^[a-z0-9 ]+$")

# 单个容量数字的合理上限（GB），超过的不当作容量。
_MAX_CAPACITY_GB = 102400


class HistorySearchError(RuntimeError):
    """历史商品库无法读取。"""


# ── 商品自身的文本 ──────────────────────────────────────────────────────


def _product_text_fields(product: dict) -> list[tuple[str, str, str]]:
    """取出商品信息里可用于核对的文本字段，返回 (字段名, 原文, 规范化文本)。"""
    fields: list[tuple[str, str, str]] = []
    for key, value in (product or {}).items():
        if not isinstance(key, str) or _SKIPPED_PRODUCT_KEYS.search(key):
            continue
        if key == "卖家昵称":
            continue
        if isinstance(value, str):
            text = value
        elif isinstance(value, list):
            text = " ".join(str(item) for item in value if isinstance(item, str))
        else:
            continue
        normalized = normalize_text(text)
        if normalized:
            fields.append((key, text, normalized))
    return fields


def _phrase_pattern(phrase: str) -> re.Pattern[str]:
    # 统一忽略大小写：判断用规范化文本，截取证据时回到原文。
    if _ASCII_PHRASE_PATTERN.fullmatch(phrase):
        # 英数字短语按完整词匹配，并允许中间出现任意空白。
        tokens = r"\s+".join(re.escape(token) for token in phrase.split())
        return re.compile(rf"(?<![a-z0-9]){tokens}(?![a-z0-9])", re.IGNORECASE)
    return re.compile(re.escape(phrase), re.IGNORECASE)


def _snippet(text: str, start: int, end: int) -> str:
    """截取命中位置附近的原文，作为可追溯的证据。"""
    left = max(0, start - _EVIDENCE_CONTEXT)
    right = min(len(text), end + _EVIDENCE_CONTEXT)
    return text[left:right].strip(" \t\r\n,，;；|")


def _snippet_around(text: str, match: re.Match[str]) -> str:
    return _snippet(text, match.start(), match.end())


# ── 容量证据 ────────────────────────────────────────────────────────────


def _to_gb(value: float, unit: str) -> float:
    return value * 1024 if unit.lower().startswith("t") else value


def _category_kind(match: re.Match[str]) -> str:
    if match.lastgroup == "ascii":
        return _ASCII_CATEGORY_KINDS[match.group(0).lower()]
    return match.lastgroup


def _nearest_category(
    text: str,
    start: int,
    end: int,
    prev_end: int,
    next_start: int,
) -> str | None:
    """判断一个容量数字描述的是内存还是硬盘。

    只在「上一个容量到这一个容量」以及「这一个容量到下一个容量」的间隙里找
    类别词，取离得最近的那个。这样「M1 16G 256G SSD」里的 16G 不会被后面
    属于 256G 的 SSD 拉过去。
    """
    before = text[max(prev_end, start - _CATEGORY_LOOKBEHIND):start]
    after = text[end:min(next_start, end + _CATEGORY_LOOKAHEAD)]
    has_prev = prev_end < start and start - prev_end <= _CATEGORY_LOOKBEHIND

    best: tuple[int, str] | None = None
    for match in _CATEGORY_WORD_PATTERN.finditer(before):
        # 紧跟在上一个容量后面的类别词属于上一个容量（「8GB 内存 512GB」里的
        # 「内存」说的是 8GB）。
        if has_prev and match.start() == 0:
            continue
        # 类别词和数字之间只允许空白或冒号之类的连接符；隔着「/」等分隔符的
        # 类别词不算（如「16g内存/512g」里的「内存」）。
        if not _CONNECTOR_PATTERN.fullmatch(before[match.end():]):
            continue
        distance = len(before) - match.end()
        if best is None or distance < best[0]:
            best = (distance, _category_kind(match))
    for match in _CATEGORY_WORD_PATTERN.finditer(after):
        if not _CONNECTOR_PATTERN.fullmatch(after[:match.start()]):
            continue
        distance = match.start()
        # 距离相同时优先取数字后面的类别词（「8GB 内存 512GB 硬盘」）。
        if best is None or distance <= best[0]:
            best = (distance, _category_kind(match))
    return best[1] if best else None


def _capacity_mentions(text: str) -> list[dict]:
    """找出文本里所有能确认类别的容量描述。

    每一项包含 kind（memory / storage）、value（GB）和 evidence（原文片段）。
    没有类别词的裸容量、「可升级至 16GB」这类非当前配置都不返回。
    """
    mentions: list[dict] = []
    combined_spans: list[tuple[int, int]] = []

    for match in _COMBINED_CAPACITY_PATTERN.finditer(text):
        first = float(match.group("first"))
        second = _to_gb(float(match.group("second")), match.group("unit") or "g")
        before = text[max(0, match.start() - _CATEGORY_LOOKBEHIND):match.start()]
        # 「16+512」约定俗成是内存 + 硬盘；前面已经写了类别的（如「硬盘 1T+512G」）
        # 不按这个约定理解。内存不会到 64GB 以上这个量级，硬盘也不会比内存小。
        is_memory_plus_storage = (
            first <= 64
            and second > first
            and second <= _MAX_CAPACITY_GB
            and not _UPGRADE_MARKER_PATTERN.search(before)
            and not _CATEGORY_WORD_PATTERN.search(before)
        )
        if not is_memory_plus_storage:
            continue
        combined_spans.append((match.start(), match.end()))
        evidence = _snippet(text, match.start(), match.end())
        mentions.append({"kind": "memory", "value": first, "evidence": evidence})
        mentions.append({"kind": "storage", "value": second, "evidence": evidence})

    matches = list(_CAPACITY_PATTERN.finditer(text))
    for index, match in enumerate(matches):
        if any(start <= match.start() < end for start, end in combined_spans):
            continue
        before = text[max(0, match.start() - _CATEGORY_LOOKBEHIND):match.start()]
        if _UPGRADE_MARKER_PATTERN.search(before):
            continue
        value = _to_gb(float(match.group("value")), match.group("unit"))
        if value > _MAX_CAPACITY_GB:
            continue
        prev_end = matches[index - 1].end() if index else 0
        next_start = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        kind = _nearest_category(text, match.start(), match.end(), prev_end, next_start)
        if kind is None:
            continue
        mentions.append(
            {
                "kind": kind,
                "value": value,
                "evidence": _snippet(text, match.start(), match.end()),
            }
        )
    return mentions


def _spec_label(spec: dict) -> str:
    value = float(spec["value"])
    text = str(int(value)) if value.is_integer() else str(value)
    return f"{SPEC_KINDS.get(spec['kind'], spec['kind'])} {text}GB"


def _spec_evidence(fields: list[tuple[str, str, str]], spec: dict) -> dict | None:
    """核对一项容量要求；能确认时返回证据，否则返回 None。"""
    wanted = float(spec["value"])
    for field_name, original, normalized in fields:
        for mention in _capacity_mentions(normalized):
            if mention["kind"] == spec["kind"] and abs(mention["value"] - wanted) < 0.5:
                # 回到原文截取片段，保留原始大小写。
                original_match = re.search(re.escape(mention["evidence"]), original, re.IGNORECASE)
                text = _snippet_around(original, original_match) if original_match else mention["evidence"]
                return {"condition": _spec_label(spec), "field": field_name, "text": text}
    return None


def _keyword_evidence(fields: list[tuple[str, str, str]], keyword: dict) -> dict | None:
    """核对一项关键词要求：任一候选写法命中，且没有被排除的写法。"""
    for phrase in keyword.get("exclude") or []:
        pattern = _phrase_pattern(phrase)
        if any(pattern.search(normalized) for _, _, normalized in fields):
            return None
    for phrase in keyword.get("phrases") or []:
        pattern = _phrase_pattern(phrase)
        for field_name, original, normalized in fields:
            # 先在规范化文本上判断命中，再回到原文里截取片段，保留原始大小写。
            if pattern.search(normalized):
                original_match = pattern.search(original)
                if original_match:
                    return {
                        "condition": keyword["label"],
                        "field": field_name,
                        "text": _snippet_around(original, original_match),
                    }
    return None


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
    labels: list[str] = []
    if conditions.get("task_name"):
        labels.append(f"任务：{conditions['task_name']}")
    labels.extend(_price_labels(conditions))
    for spec in conditions.get("specs") or []:
        if spec.get("kind") in SPEC_KINDS and spec.get("value") is not None:
            labels.append(_spec_label(spec))
    for keyword in conditions.get("keywords") or []:
        if keyword.get("label"):
            labels.append(keyword["label"])
    if conditions.get("include_hidden"):
        labels.append("包含隐藏商品")
    return labels


# ── 查询 ────────────────────────────────────────────────────────────────


def _build_sql(conditions: dict, sort_by: str, sort_order: str) -> tuple[str, list]:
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

    order = SORT_OPTIONS.get((sort_by, sort_order), SORT_OPTIONS[(DEFAULT_SORT_BY, DEFAULT_SORT_ORDER)])
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = (
        "SELECT id, result_filename, task_name, crawl_time, price, price_display, "
        "item_id, title, link, status, raw_json "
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

    sql, params = _build_sql(conditions, sort_by, sort_order)
    include_hidden = bool(conditions.get("include_hidden"))
    specs = [spec for spec in conditions.get("specs") or [] if spec.get("kind") in SPEC_KINDS]
    keywords = [item for item in conditions.get("keywords") or [] if item.get("phrases")]

    task_name = conditions.get("task_name")
    price_labels = _price_labels(conditions)
    blacklist_cache: dict[str, list[str]] = {}
    matched: list[dict] = []

    try:
        with sqlite_connection(read_only=True) as conn:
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
                fields = _product_text_fields(product)

                keyword_hits = [_keyword_evidence(fields, keyword) for keyword in keywords]
                if any(hit is None for hit in keyword_hits):
                    continue
                spec_hits = [_spec_evidence(fields, spec) for spec in specs]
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
