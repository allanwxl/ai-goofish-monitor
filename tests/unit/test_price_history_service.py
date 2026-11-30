from datetime import date, timedelta

import pytest

from src.services.price_history_service import (
    build_item_price_context,
    build_price_article,
    build_price_history_insights,
    load_price_snapshots,
    record_market_snapshots,
)


@pytest.mark.parametrize(
    "current, latest_count, history_days, age, verdict, reason, change",
    [
        (90, 5, 3, 7, "low", None, -10),
        (90.01, 5, 3, 0, "typical", None, -9.99),
        (110, 5, 3, 0, "high", None, 10),
        (90, 5, 3, 8, "insufficient", "stale", -10),
        (90, 4, 3, 0, "insufficient", "latest_samples", -10),
        (90, 5, 2, 0, "insufficient", "historical_days", None),
    ],
)
def test_price_article_uses_visible_calendar_samples_and_latest_run(
    tmp_path, monkeypatch, current, latest_count, history_days, age, verdict, reason, change
):
    monkeypatch.chdir(tmp_path)
    end_day = date(2026, 11, 30)

    def record(day, time, prices):
        record_market_snapshots(
            keyword="camera",
            task_name="Camera",
            run_id=f"{day}T{time}",
            snapshot_time=f"{day}T{time}",
            items=[
                *({"商品ID": str(index), "当前售价": price} for index, price in enumerate(prices, 1)),
                {"商品ID": "hidden", "当前售价": 999},
            ],
        )

    record(date(2026, 10, 31), "23:50:00", [300] * 3)
    record(date(2026, 11, 1), "00:20:00", [80] * 3)
    record(date(2026, 11, 20), "08:00:00", [100] * 3)
    record(date(2026, 11, 25), "08:00:00", [120] * (3 if history_days == 3 else 2))
    record(end_day, "08:00:00", [150] * 8)
    record(end_day, "12:00:00", [current] * latest_count + [1, 1, 1])

    article = build_price_article(
        "camera", visible_item_ids={str(index) for index in range(1, 9)}, today=end_day + timedelta(days=age)
    )
    assert article["keyword"] == "camera"
    assert article["window_start"] == "2026-11-01"
    assert article["window_end"] == "2026-11-30"
    assert [point["day"] for point in article["daily_trend"]] == [
        "2026-11-01", "2026-11-20", "2026-11-25", "2026-11-30",
    ]
    assert article["latest_snapshot_at"] == "2026-11-30T12:00:00"
    assert article["latest_median_price"] == current
    assert article["latest_sample_count"] == latest_count
    assert article["historical_day_count"] == history_days
    assert article["historical_baseline"] == (100 if history_days == 3 else None)
    assert article["change_percent"] == change
    assert article["verdict"] == verdict
    assert article["insufficient_reason"] == reason


def test_record_market_snapshots_and_build_price_history_insights(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    seen_item_ids = set()

    run1_items = [
        {
            "商品ID": "1001",
            "商品标题": "Sony A7M4 单机",
            "当前售价": "¥10000",
            "商品标签": ["验货宝"],
            "发货地区": "上海",
            "卖家昵称": "卖家A",
            "商品链接": "https://www.goofish.com/item?id=1001",
            "发布时间": "2026-01-01 09:00",
        },
        {
            "商品ID": "1002",
            "商品标题": "Sony A7M4 套机",
            "当前售价": "¥12000",
            "商品标签": ["包邮"],
            "发货地区": "杭州",
            "卖家昵称": "卖家B",
            "商品链接": "https://www.goofish.com/item?id=1002",
            "发布时间": "2026-01-01 10:00",
        },
    ]
    run2_items = [
        {
            "商品ID": "1001",
            "商品标题": "Sony A7M4 单机",
            "当前售价": "¥9500",
            "商品标签": ["验货宝"],
            "发货地区": "上海",
            "卖家昵称": "卖家A",
            "商品链接": "https://www.goofish.com/item?id=1001",
            "发布时间": "2026-01-02 09:00",
        },
        {
            "商品ID": "1003",
            "商品标题": "Sony A7M4 全套",
            "当前售价": "¥13000",
            "商品标签": ["同城"],
            "发货地区": "南京",
            "卖家昵称": "卖家C",
            "商品链接": "https://www.goofish.com/item?id=1003",
            "发布时间": "2026-01-02 11:00",
        },
    ]

    inserted_run1 = record_market_snapshots(
        keyword="sony a7m4",
        task_name="Sony A7M4 监控",
        items=run1_items,
        run_id="run-1",
        snapshot_time="2026-01-01T12:00:00",
        seen_item_ids=seen_item_ids,
    )
    assert len(inserted_run1) == 2

    inserted_run2 = record_market_snapshots(
        keyword="sony a7m4",
        task_name="Sony A7M4 监控",
        items=run2_items,
        run_id="run-2",
        snapshot_time="2026-01-02T12:00:00",
        seen_item_ids=set(),
    )
    assert len(inserted_run2) == 2

    snapshots = load_price_snapshots("sony a7m4")
    assert len(snapshots) == 4

    insights = build_price_history_insights("sony a7m4")
    assert insights["market_summary"]["sample_count"] == 2
    assert insights["market_summary"]["avg_price"] == 11250.0
    assert insights["market_summary"]["min_price"] == 9500.0
    assert insights["history_summary"]["unique_items"] == 3
    assert len(insights["daily_trend"]) == 2
    assert insights["daily_trend"][0]["day"] == "2026-01-01"
    assert insights["daily_trend"][1]["day"] == "2026-01-02"

    item_context = build_item_price_context(
        snapshots,
        item_id="1001",
        current_price=9500.0,
    )
    assert item_context["observation_count"] == 2
    assert item_context["min_price"] == 9500.0
    assert item_context["max_price"] == 10000.0
    assert item_context["price_change_amount"] == -500.0
    assert item_context["deal_label"] == "高性价比"


def _items(prices: list[str], prefix: str = "100") -> list[dict]:
    """按价格列表生成快照用的商品数据。"""
    return [
        {
            "商品ID": f"{prefix}{index}",
            "商品标题": f"商品 {index}",
            "当前售价": price,
            "商品链接": f"https://www.goofish.com/item?id={prefix}{index}",
        }
        for index, price in enumerate(prices)
    ]


def test_outlier_prices_excluded_from_market_stats(tmp_path, monkeypatch):
    """¥1 占位价这类离群低价不参与统计，也不该把最低价打成 ¥1。"""
    monkeypatch.chdir(tmp_path)

    record_market_snapshots(
        keyword="k100",
        task_name="K100 监控",
        items=_items(["¥3000", "¥4000", "¥5000", "¥1"]),
        run_id="run-1",
        snapshot_time="2026-01-01T12:00:00",
        seen_item_ids=set(),
    )

    market = build_price_history_insights("k100")["market_summary"]
    assert market["filtered_count"] == 1
    assert market["sample_count"] == 3
    assert market["min_price"] == 3000.0
    assert market["avg_price"] == 4000.0
    assert market["median_price"] == 4000.0


def test_daily_trend_excludes_outlier_prices(tmp_path, monkeypatch):
    """每日曲线的均价/中位数同样要清洗，否则曲线会被离群价拉出尖刺。"""
    monkeypatch.chdir(tmp_path)

    record_market_snapshots(
        keyword="k100",
        task_name="K100 监控",
        items=_items(["¥3000", "¥4000", "¥5000", "¥1"]),
        run_id="run-1",
        snapshot_time="2026-01-01T12:00:00",
        seen_item_ids=set(),
    )

    trend = build_price_history_insights("k100")["daily_trend"]
    assert len(trend) == 1
    assert trend[0]["filtered_count"] == 1
    assert trend[0]["sample_count"] == 3
    assert trend[0]["min_price"] == 3000.0
    assert trend[0]["avg_price"] == 4000.0
    assert trend[0]["median_price"] == 4000.0


def test_history_summary_excludes_outlier_prices(tmp_path, monkeypatch):
    """历史概览的最低价同样不能是 ¥1。"""
    monkeypatch.chdir(tmp_path)

    record_market_snapshots(
        keyword="k100",
        task_name="K100 监控",
        items=_items(["¥3000", "¥4000", "¥5000", "¥1"]),
        run_id="run-1",
        snapshot_time="2026-01-01T12:00:00",
        seen_item_ids=set(),
    )

    history = build_price_history_insights("k100")["history_summary"]
    assert history["filtered_count"] == 1
    assert history["min_price"] == 3000.0
    assert history["avg_price"] == 4000.0
    # 唯一商品数是覆盖面指标，仍统计全部去重商品
    assert history["unique_items"] == 4


def test_low_price_market_is_not_over_filtered(tmp_path, monkeypatch):
    """整体价格带本来就低的市场不能被误判成离群。"""
    monkeypatch.chdir(tmp_path)

    record_market_snapshots(
        keyword="贴膜",
        task_name="贴膜监控",
        items=_items(["¥30", "¥35", "¥40"]),
        run_id="run-1",
        snapshot_time="2026-01-01T12:00:00",
        seen_item_ids=set(),
    )

    market = build_price_history_insights("贴膜")["market_summary"]
    assert market["filtered_count"] == 0
    assert market["sample_count"] == 3
    assert market["min_price"] == 30.0
    assert market["avg_price"] == 35.0


def test_single_sample_is_never_filtered(tmp_path, monkeypatch):
    """只有一条样本时不做离群过滤，避免自我剔除。"""
    monkeypatch.chdir(tmp_path)

    record_market_snapshots(
        keyword="k100",
        task_name="K100 监控",
        items=_items(["¥1"]),
        run_id="run-1",
        snapshot_time="2026-01-01T12:00:00",
        seen_item_ids=set(),
    )

    market = build_price_history_insights("k100")["market_summary"]
    assert market["filtered_count"] == 0
    assert market["sample_count"] == 1
    assert market["min_price"] == 1.0


def test_zero_price_is_ignored(tmp_path, monkeypatch):
    """¥0 是硬无效值，不进统计，但计入剔除条数。"""
    monkeypatch.chdir(tmp_path)

    record_market_snapshots(
        keyword="k100",
        task_name="K100 监控",
        items=_items(["¥3000", "¥4000", "¥0"]),
        run_id="run-1",
        snapshot_time="2026-01-01T12:00:00",
        seen_item_ids=set(),
    )

    market = build_price_history_insights("k100")["market_summary"]
    assert market["filtered_count"] == 1
    assert market["sample_count"] == 2
    assert market["min_price"] == 3000.0
    assert market["avg_price"] == 3500.0


def test_item_own_history_is_not_statistically_filtered(tmp_path, monkeypatch):
    """商品自身的历史挂牌价是真实数据，不做离群过滤；但市场均价要清洗。"""
    monkeypatch.chdir(tmp_path)

    record_market_snapshots(
        keyword="k100",
        task_name="K100 监控",
        items=[
            {
                "商品ID": "1001",
                "商品标题": "K100 机器",
                "当前售价": "¥3000",
                "商品链接": "https://www.goofish.com/item?id=1001",
            },
            {
                "商品ID": "1002",
                "商品标题": "K100 套装",
                "当前售价": "¥4000",
                "商品链接": "https://www.goofish.com/item?id=1002",
            },
        ],
        run_id="run-1",
        snapshot_time="2026-01-01T12:00:00",
        seen_item_ids=set(),
    )
    record_market_snapshots(
        keyword="k100",
        task_name="K100 监控",
        items=[
            {
                "商品ID": "1001",
                "商品标题": "K100 机器",
                "当前售价": "¥1",
                "商品链接": "https://www.goofish.com/item?id=1001",
            },
            {
                "商品ID": "1003",
                "商品标题": "K100 全套",
                "当前售价": "¥5000",
                "商品链接": "https://www.goofish.com/item?id=1003",
            },
        ],
        run_id="run-2",
        snapshot_time="2026-01-02T12:00:00",
        seen_item_ids=set(),
    )

    snapshots = load_price_snapshots("k100")
    item_context = build_item_price_context(
        snapshots,
        item_id="1001",
        current_price=1.0,
    )
    # 商品自身历史保持原样：两次观察，最低价就是 ¥1
    assert item_context["observation_count"] == 2
    assert item_context["min_price"] == 1.0
    assert item_context["max_price"] == 3000.0
    # 但市场均价要剔除 ¥1，离群价不能污染市场口径
    assert item_context["market_avg_price"] == 5000.0
