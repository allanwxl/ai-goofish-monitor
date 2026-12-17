"""把存量记录标记为「待重判」，让下一次状态巡检立即用新判定逻辑复核。

默认只做 dry-run 打印影响面；确认后加 ``--apply`` 才会清空 ``status_checked_at``。
它不改业务状态本身，只让 ``load_status_recheck_queue`` 重新选中这些记录——
复核结果仍由多来源判定（详情 + 卖家列表 + 页面文案）得出。

用法：
    python scripts/rejudge_listing_status.py --keyword "MacBook Air M1"
    python scripts/rejudge_listing_status.py --keyword "MacBook Air M1" --apply
    # 然后触发一次巡检（Web 手动巡检接口，或直接跑独立巡检）
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.infrastructure.persistence.sqlite_connection import sqlite_connection
from src.infrastructure.persistence.storage_names import build_result_filename


def main() -> int:
    parser = argparse.ArgumentParser(description="标记存量记录为待重判在售状态")
    parser.add_argument("--keyword", required=True, help="结果文件名对应的关键词")
    parser.add_argument(
        "--status",
        default="active,unknown",
        help="要重判的 listing_status，逗号分隔 (默认 active,unknown)",
    )
    parser.add_argument("--apply", action="store_true", help="真正执行更新")
    args = parser.parse_args()

    statuses = [item.strip() for item in args.status.split(",") if item.strip()]
    if not statuses:
        print("--status 不能为空")
        return 1
    filename = build_result_filename(args.keyword)
    placeholders = ", ".join("?" for _ in statuses)

    with sqlite_connection() as conn:
        preview = conn.execute(
            f"""
            SELECT listing_status, COUNT(*) AS total
            FROM result_items
            WHERE result_filename = ?
              AND listing_status IN ({placeholders})
              AND NOT (status_source = 'manual' AND listing_status IN ('sold', 'delisted'))
            GROUP BY listing_status
            """,
            (filename, *statuses),
        ).fetchall()
        total = sum(int(row["total"]) for row in preview)
        print(f"结果文件: {filename}")
        for row in preview:
            print(f"  {row['listing_status']}: {row['total']} 条")
        print(f"合计待重判: {total} 条")

        if not args.apply:
            print("dry-run 模式，未修改数据。确认后加 --apply 执行。")
            return 0

        if total == 0:
            print("没有需要重判的记录。")
            return 0

        cursor = conn.execute(
            f"""
            UPDATE result_items
            SET status_checked_at = NULL
            WHERE result_filename = ?
              AND listing_status IN ({placeholders})
              AND NOT (status_source = 'manual' AND listing_status IN ('sold', 'delisted'))
            """,
            (filename, *statuses),
        )
        conn.commit()
        print(f"已标记 {cursor.rowcount} 条记录待重判（status_checked_at 置空）。")
        print("下一步：触发一次状态巡检（ITEM_STATUS_RECHECK_LIMIT 可临时调大）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
