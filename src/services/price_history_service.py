"""
价格历史记录与聚合服务
"""
from __future__ import annotations

import json
import math
import os
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
from statistics import median
from typing import Any, Iterable, Optional

from src.infrastructure.persistence.sqlite_bootstrap import bootstrap_sqlite_storage
from src.infrastructure.persistence.sqlite_connection import sqlite_connection

PRICE_HISTORY_DIR = "price_history"
DEFAULT_HISTORY_WINDOW_DAYS = 30
# 低价离群判定：价格低于样本中位数该比例时，视为占位价/配件价，不参与统计
DEFAULT_OUTLIER_RATIO = 0.2


def normalize_keyword_slug(keyword: str) -> str:
    text = "".join(
        char for char in str(keyword or "").lower().replace(" ", "_")
        if char.isalnum() or char in "_-"
    ).rstrip("_")
    return text or "unknown"


def build_price_history_path(keyword: str) -> str:
    return os.path.join(
        PRICE_HISTORY_DIR,
        f"{normalize_keyword_slug(keyword)}_history.jsonl",
    )


def parse_price_value(value: Any) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return round(float(value), 2)

    text = str(value).strip().replace("¥", "").replace(",", "")
    if not text or text in {"价格异常", "暂无", "-", "N/A"}:
        return None
    if text.endswith("万"):
        text = str(float(text[:-1]) * 10000)
    try:
        return round(float(text), 2)
    except (TypeError, ValueError):
        return None


def _safe_iso_datetime(value: Optional[str]) -> str:
    if value:
        return value
    return datetime.now().isoformat()


def _to_day(iso_text: str) -> str:
    return iso_text[:10]


def _build_snapshot_record(
    *,
    keyword: str,
    task_name: str,
    item: dict,
    run_id: str,
    snapshot_time: str,
) -> Optional[dict]:
    item_id = str(item.get("商品ID") or "").strip()
    link = str(item.get("商品链接") or "").strip()
    unique_id = item_id or link
    price_value = parse_price_value(item.get("当前售价"))
    if not unique_id or price_value is None:
        return None

    return {
        "snapshot_time": snapshot_time,
        "snapshot_day": _to_day(snapshot_time),
        "run_id": run_id,
        "task_name": task_name,
        "keyword": keyword,
        "item_id": unique_id,
        "title": item.get("商品标题") or "",
        "price": price_value,
        "price_display": item.get("当前售价") or "",
        "tags": item.get("商品标签") or [],
        "region": item.get("发货地区") or "",
        "seller": item.get("卖家昵称") or "",
        "publish_time": item.get("发布时间") or "",
        "link": link,
    }


def record_market_snapshots(
    *,
    keyword: str,
    task_name: str,
    items: Iterable[dict],
    run_id: str,
    snapshot_time: Optional[str] = None,
    seen_item_ids: Optional[set[str]] = None,
) -> list[dict]:
    snapshot_time = _safe_iso_datetime(snapshot_time)
    seen = seen_item_ids if seen_item_ids is not None else set()
    records: list[dict] = []

    for item in items:
        record = _build_snapshot_record(
            keyword=keyword,
            task_name=task_name,
            item=item,
            run_id=run_id,
            snapshot_time=snapshot_time,
        )
        if record is None or record["item_id"] in seen:
            continue
        seen.add(record["item_id"])
        records.append(record)

    if not records:
        return []

    bootstrap_sqlite_storage()
    keyword_slug = normalize_keyword_slug(keyword)
    with sqlite_connection() as conn:
        for record in records:
            conn.execute(
                """
                INSERT OR IGNORE INTO price_snapshots (
                    keyword_slug, keyword, task_name, snapshot_time, snapshot_day,
                    run_id, item_id, title, price, price_display, tags_json, region,
                    seller, publish_time, link
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    keyword_slug,
                    record.get("keyword", keyword),
                    record.get("task_name", task_name),
                    record.get("snapshot_time", snapshot_time),
                    record.get("snapshot_day", _to_day(snapshot_time)),
                    record.get("run_id", run_id),
                    record.get("item_id", ""),
                    record.get("title", ""),
                    record.get("price"),
                    record.get("price_display", ""),
                    json.dumps(record.get("tags") or [], ensure_ascii=False),
                    record.get("region", ""),
                    record.get("seller", ""),
                    record.get("publish_time", ""),
                    record.get("link", ""),
                ),
            )
        conn.commit()
    return records


def load_price_snapshots(keyword: str) -> list[dict]:
    bootstrap_sqlite_storage()
    with sqlite_connection() as conn:
        return load_price_snapshots_from_conn(conn, keyword)


def _snapshot_from_row(row) -> dict:
    return {
        "snapshot_time": row["snapshot_time"],
        "snapshot_day": row["snapshot_day"],
        "run_id": row["run_id"],
        "task_name": row["task_name"],
        "keyword": row["keyword"],
        "item_id": row["item_id"],
        "title": row["title"],
        "price": row["price"],
        "price_display": row["price_display"],
        "tags": json.loads(row["tags_json"] or "[]"),
        "region": row["region"],
        "seller": row["seller"],
        "publish_time": row["publish_time"],
        "link": row["link"],
    }


def load_price_snapshots_from_conn(conn, keyword: str) -> list[dict]:
    rows = conn.execute(
        """
        SELECT * FROM price_snapshots
        WHERE keyword_slug = ?
        ORDER BY snapshot_time ASC, id ASC
        """,
        (normalize_keyword_slug(keyword),),
    )
    return [_snapshot_from_row(row) for row in rows]


def query_recent_price_snapshots(conn, keyword: str, *, item_id: str, limit: int) -> tuple[int, list[dict]]:
    where = "keyword_slug = ?"
    params = (normalize_keyword_slug(keyword),)
    if item_id:
        where += " AND item_id = ?"
        params += (item_id,)

    total = conn.execute(f"SELECT COUNT(*) FROM price_snapshots WHERE {where}", params).fetchone()[0]
    rows = conn.execute(
        f"""
        SELECT * FROM price_snapshots
        WHERE {where}
        ORDER BY snapshot_time DESC, id DESC
        LIMIT ?
        """,
        (*params, limit),
    ).fetchall()
    return total, [_snapshot_from_row(row) for row in reversed(rows)]


def delete_price_snapshots(keyword: str) -> int:
    bootstrap_sqlite_storage()
    with sqlite_connection() as conn:
        cursor = conn.execute(
            "DELETE FROM price_snapshots WHERE keyword_slug = ?",
            (normalize_keyword_slug(keyword),),
        )
        conn.commit()
    return int(cursor.rowcount or 0)


def _dedupe_latest(records: Iterable[dict], group_key: str) -> list[dict]:
    latest_by_key: dict[str, dict] = {}
    for record in records:
        key = str(record.get(group_key) or "").strip()
        if not key:
            continue
        latest_by_key[key] = record
    return list(latest_by_key.values())


def _valid_prices(records: Iterable[dict]) -> tuple[list[float], int]:
    """取出有效价格，返回 (有效价格列表, 硬无效值条数)。

    无法解析（非数字）或 <= 0 的价格属于硬无效值，直接丢弃——它们本来就不算
    有效样本，跟统计性的离群过滤是两回事。
    """
    prices: list[float] = []
    invalid_count = 0
    for record in records:
        value = parse_price_value(record.get("price"))
        if value is None:
            continue
        if not math.isfinite(value) or value <= 0:
            invalid_count += 1
            continue
        prices.append(float(value))
    return prices, invalid_count


def _filter_price_outliers(
    prices: list[float],
    *,
    ratio: float = DEFAULT_OUTLIER_RATIO,
) -> tuple[list[float], int]:
    """剔除明显不成比例的低价，返回 (保留价格, 被剔除条数)。

    以样本中位数为基准，低于 中位数 × ratio 的价格视为离群（¥1 占位价、
    配件价这类）。中位数对离群值不敏感，基准不会被污染；且中位数恒 >= 阈值，
    因此样本永远不会被清空（至少一半价格保留）。
    """
    if len(prices) < 2:
        return prices, 0
    reference = float(median(prices))
    if reference <= 0:
        return prices, 0
    threshold = reference * ratio
    kept = [price for price in prices if price >= threshold]
    return kept, len(prices) - len(kept)


def _summarize_prices(records: Iterable[dict]) -> dict:
    """汇总一组价格样本。

    sample_count 是参与统计的有效样本数，filtered_count 是被剔除的条数
    （硬无效值 + 离群低价），两者相加等于能解析出数字的样本总数。
    """
    prices, invalid_count = _valid_prices(records)
    kept, outlier_count = _filter_price_outliers(prices)
    filtered_count = invalid_count + outlier_count

    if not kept:
        return {
            "sample_count": 0,
            "filtered_count": filtered_count,
            "avg_price": None,
            "median_price": None,
            "min_price": None,
            "max_price": None,
        }

    return {
        "sample_count": len(kept),
        "filtered_count": filtered_count,
        "avg_price": round(sum(kept) / len(kept), 2),
        "median_price": round(float(median(kept)), 2),
        "min_price": round(min(kept), 2),
        "max_price": round(max(kept), 2),
    }


def _build_daily_trend(snapshots: list[dict]) -> list[dict]:
    grouped: dict[str, list[dict]] = defaultdict(list)
    for snapshot in snapshots:
        grouped[str(snapshot.get("snapshot_day") or "")].append(snapshot)

    points: list[dict] = []
    for day in sorted(grouped.keys()):
        day_records = _dedupe_latest(grouped[day], "item_id")
        summary = _summarize_prices(day_records)
        summary["day"] = day
        points.append(summary)
    return points


def _recent_window_snapshots(snapshots: list[dict], window_days: int) -> list[dict]:
    if not snapshots:
        return []
    latest_time = max(str(record.get("snapshot_time") or "") for record in snapshots)
    latest_dt = datetime.fromisoformat(latest_time)
    filtered = []
    for record in snapshots:
        current_time = datetime.fromisoformat(str(record.get("snapshot_time") or latest_time))
        if (latest_dt - current_time).days <= max(0, window_days):
            filtered.append(record)
    return filtered


def _resolve_deal_label(score: int) -> str:
    if score >= 65:
        return "高性价比"
    if score >= 50:
        return "值得关注"
    if score >= 40:
        return "价格正常"
    return "价格偏高"


def build_item_price_context(
    snapshots: list[dict],
    *,
    item_id: str,
    current_price: Optional[float],
    market_snapshots: Optional[list[dict]] = None,
) -> dict:
    if not item_id:
        return {"observation_count": 0, "deal_score": None, "deal_label": "暂无数据"}

    item_snapshots = [record for record in snapshots if str(record.get("item_id")) == str(item_id)]
    if not item_snapshots:
        return {"observation_count": 0, "deal_score": None, "deal_label": "暂无数据"}

    latest_item_snapshot = item_snapshots[-1]
    price_now = current_price if current_price is not None else parse_price_value(latest_item_snapshot.get("price"))
    # 商品自身的历史价格不做离群过滤：那是该商品真实的挂牌历史，过滤会掩盖
    # 真实降价。这里只剔除无法解析或 <= 0 的硬无效值。
    historical_prices, _ = _valid_prices(item_snapshots)
    source_snapshots = market_snapshots if market_snapshots is not None else snapshots
    latest_run_id = str(source_snapshots[-1].get("run_id") or "") if source_snapshots else ""
    latest_market = _dedupe_latest(
        [record for record in source_snapshots if str(record.get("run_id") or "") == latest_run_id],
        "item_id",
    )
    market_summary = _summarize_prices(latest_market)
    market_avg = market_summary.get("avg_price")
    market_median = market_summary.get("median_price")

    score = 50
    if price_now is not None and market_avg:
        score += int(((market_avg - price_now) / market_avg) * 60)
    if price_now is not None and historical_prices:
        historical_max = max(historical_prices)
        if historical_max > 0:
            score += int(((historical_max - price_now) / historical_max) * 20)
        if math.isclose(price_now, min(historical_prices), rel_tol=0.001):
            score += 8
    score = max(0, min(100, score))

    previous_price = historical_prices[-2] if len(historical_prices) >= 2 else None
    change_amount = None if previous_price is None or price_now is None else round(price_now - previous_price, 2)
    change_percent = None
    if change_amount is not None and previous_price:
        change_percent = round(change_amount / previous_price * 100, 2)

    return {
        "observation_count": len(historical_prices),
        "current_price": price_now,
        "avg_price": round(sum(historical_prices) / len(historical_prices), 2),
        "median_price": round(float(median(historical_prices)), 2),
        "min_price": round(min(historical_prices), 2),
        "max_price": round(max(historical_prices), 2),
        "first_seen_at": item_snapshots[0].get("snapshot_time"),
        "last_seen_at": latest_item_snapshot.get("snapshot_time"),
        "market_avg_price": market_avg,
        "market_median_price": market_median,
        "price_change_amount": change_amount,
        "price_change_percent": change_percent,
        "deal_score": score,
        "deal_label": _resolve_deal_label(score),
    }


def build_market_reference(
    *,
    keyword: str,
    item: dict,
    current_market_items: list[dict],
    historical_snapshots: list[dict],
) -> dict:
    current_market_records = []
    for market_item in current_market_items:
        price = parse_price_value(market_item.get("当前售价"))
        if price is None:
            continue
        current_market_records.append({"price": price})

    market_snapshot = _summarize_prices(current_market_records)
    history_summary = _summarize_prices(_dedupe_latest(historical_snapshots, "item_id"))
    item_context = build_item_price_context(
        historical_snapshots,
        item_id=str(item.get("商品ID") or ""),
        current_price=parse_price_value(item.get("当前售价")),
    )
    return {
        "当前搜索样本": market_snapshot,
        "历史价格概览": history_summary,
        "本商品价格位置": item_context,
        "关键词": keyword,
    }


def build_price_history_insights(
    keyword: str,
    *,
    window_days: int = DEFAULT_HISTORY_WINDOW_DAYS,
    visible_item_ids: Optional[set[str]] = None,
) -> dict:
    return summarize_price_history(
        load_price_snapshots(keyword),
        window_days=window_days,
        visible_item_ids=visible_item_ids,
    )


def summarize_price_history(
    snapshots: list[dict],
    *,
    window_days: int = DEFAULT_HISTORY_WINDOW_DAYS,
    visible_item_ids: Optional[set[str]] = None,
) -> dict:
    if visible_item_ids is not None:
        snapshots = [
            snapshot
            for snapshot in snapshots
            if str(snapshot.get("item_id") or "") in visible_item_ids
        ]
    if not snapshots:
        return {
            "market_summary": _summarize_prices([]),
            "history_summary": {"unique_items": 0, **_summarize_prices([])},
            "daily_trend": [],
            "latest_snapshot_at": None,
        }

    recent_snapshots = _recent_window_snapshots(snapshots, window_days)
    latest_run_id = str(snapshots[-1].get("run_id") or "")
    latest_run_snapshots = _dedupe_latest(
        [record for record in snapshots if str(record.get("run_id") or "") == latest_run_id],
        "item_id",
    )
    latest_records_by_item = _dedupe_latest(recent_snapshots, "item_id")

    return {
        "market_summary": {
            **_summarize_prices(latest_run_snapshots),
            "snapshot_time": snapshots[-1].get("snapshot_time"),
        },
        "history_summary": {
            "unique_items": len(latest_records_by_item),
            **_summarize_prices(latest_records_by_item),
        },
        "daily_trend": _build_daily_trend(recent_snapshots),
        "latest_snapshot_at": snapshots[-1].get("snapshot_time"),
    }


def build_price_article(
    keyword: str,
    *,
    visible_item_ids: set[str],
    today: date | None = None,
) -> dict:
    insights = build_price_history_insights(keyword, visible_item_ids=visible_item_ids)
    latest_snapshot_at = insights["latest_snapshot_at"]
    end_day = datetime.fromisoformat(latest_snapshot_at).date() if latest_snapshot_at else None
    start_day = end_day - timedelta(days=DEFAULT_HISTORY_WINDOW_DAYS - 1) if end_day else None
    window_start = start_day.isoformat() if start_day else None
    window_end = end_day.isoformat() if end_day else None

    # The results page uses an elapsed-time window. The article uses calendar days.
    daily_trend = [
        {"day": point["day"], "sample_count": point["sample_count"], "median_price": point["median_price"]}
        for point in insights["daily_trend"]
        if window_start and window_end and window_start <= point["day"] <= window_end
    ]
    historical_medians = [
        Decimal(str(point["median_price"]))
        for point in daily_trend
        if point["day"] != window_end and point["sample_count"] >= 3
    ]
    baseline = (
        median(historical_medians).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if len(historical_medians) >= 3 else None
    )
    latest = insights["market_summary"]
    current = latest["median_price"]
    change_pct = None
    if baseline and current is not None:
        change_pct = (Decimal(str(current)) - baseline) / baseline * 100

    reason = None
    if end_day is None:
        reason = "no_snapshots"
    elif ((today or date.today()) - end_day).days > 7:
        reason = "stale"
    elif latest["sample_count"] < 5:
        reason = "latest_samples"
    elif change_pct is None:
        reason = "historical_days"

    verdict = "insufficient"
    if reason is None and change_pct is not None:
        if change_pct <= -10:
            verdict = "low"
        elif change_pct >= 10:
            verdict = "high"
        else:
            verdict = "typical"

    return {
        "keyword": keyword,
        "window_start": window_start,
        "window_end": window_end,
        "latest_snapshot_at": latest_snapshot_at,
        "daily_trend": daily_trend,
        "latest_sample_count": latest["sample_count"],
        "latest_median_price": current,
        "historical_day_count": len(historical_medians),
        "historical_baseline": float(baseline) if baseline is not None else None,
        "change_percent": (
            float(change_pct.quantize(Decimal("0.01"), rounding=ROUND_DOWN))
            if change_pct is not None else None
        ),
        "verdict": verdict,
        "insufficient_reason": reason,
    }
