"""
Agent 运行期依赖：上一轮条件、可选任务名、分页排序，以及最近一次检索快照。

商品明细只存在 ``SearchSnapshot`` 里，由工具写入、编排层读出；模型只能看到工具
返回的精简摘要，拿不到完整商品列表，也就没有复述或编造的余地。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from src.services.history_search_service import condition_groups


@dataclass
class SearchSnapshot:
    """一次 ``search_history_tool`` 调用落下的完整结果。"""

    conditions: dict[str, Any]
    condition_labels: list[str]
    condition_diff: list[dict]
    total_items: int
    page: int
    limit: int
    items: list[dict]


@dataclass
class ChatSearchDeps:
    previous_conditions: dict[str, Any]
    task_names: list[str]
    page: int
    limit: int
    sort_by: str
    sort_order: str
    last_search: Optional[SearchSnapshot] = None
    relaxed: bool = False
    search_calls: int = 0
    price_overview: Optional[dict] = None
    notes: list[str] = field(default_factory=list)


def compute_condition_diff(previous: dict, current: dict) -> list[dict]:
    """对比前后两轮条件，产出 ``[{"op": "add"|"remove"|"update", "label": "..."}]``。

    按条件类别归一化后再比：同一类别换了取值算 ``update``，新增 / 取消算
    ``add`` / ``remove``，不会出现「价格一删一加」这种噪音。
    """
    before = condition_groups(previous or {})
    after = condition_groups(current or {})

    diff: list[dict] = []
    for key, label in after.items():
        if key not in before:
            diff.append({"op": "add", "label": label})
        elif before[key] != label:
            diff.append({"op": "update", "label": label})
    for key, label in before.items():
        if key not in after:
            diff.append({"op": "remove", "label": label})
    return diff
