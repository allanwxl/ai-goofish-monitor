"""
PydanticAI 编排层的强类型输入 / 输出。

模型只被允许输出「条件增量」和一段简短说明：商品标题、价格、链接、图片、在售状态
与匹配依据全部来自本地数据库，模型既看不到完整商品列表，也不允许复述或编造。
"""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field


class KeywordConditionModel(BaseModel):
    """一条文字类条件：任一候选写法命中即满足，排除写法出现即不计入。"""

    label: str = Field(description="简短的中文条件名，例如「机型 MacBook Air M1」")
    phrases: list[str] = Field(description="商品标题里可能出现的写法，用小写")
    exclude: list[str] = Field(default_factory=list, description="出现即排除的写法")


class KeywordDeltaModel(BaseModel):
    add: list[KeywordConditionModel] = Field(default_factory=list)
    remove: list[str] = Field(default_factory=list, description="要取消的条件名")


class SpecConditionModel(BaseModel):
    kind: Literal["memory", "storage"]
    value: float = Field(gt=0, description="以 GB 计，1TB 按 1024 计算")


class SpecDeltaModel(BaseModel):
    add: list[SpecConditionModel] = Field(default_factory=list)
    remove: list[Literal["memory", "storage"]] = Field(default_factory=list)


class ConditionDeltaModel(BaseModel):
    """本轮对「当前检索条件」的修改。

    只填本轮真正发生变化的字段。``model_fields_set`` 用来区分「没传（保持不变）」
    与「显式传 null（取消该条件）」，所以不要给这些字段填默认值来表达「不变」。
    """

    reset: bool = Field(
        default=False,
        description="仅当用户明确要求重新开始、清空全部条件时为 true",
    )
    task_name: Optional[str] = Field(
        default=None,
        description="从可选任务名中原样选择；传 null 表示取消任务限定",
    )
    min_price: Optional[float] = Field(default=None, description="最低价（元）；null 表示取消")
    max_price: Optional[float] = Field(default=None, description="最高价（元）；null 表示取消")
    include_hidden: Optional[bool] = Field(
        default=None, description="是否包含已隐藏的商品；null 表示不变"
    )
    only_available: Optional[bool] = Field(
        default=None, description="是否只看仍在售的商品；null 表示不变"
    )
    keywords: Optional[KeywordDeltaModel] = Field(default=None)
    specs: Optional[SpecDeltaModel] = Field(default=None)

    def to_delta_dict(self) -> dict:
        """导出本轮显式出现的字段，直接喂给 ``result_chat_service.apply_delta``。"""
        return self.model_dump(exclude_unset=True)


class ConditionDiffItem(BaseModel):
    op: Literal["add", "remove", "update"]
    label: str


class ChatAgentOutput(BaseModel):
    """Agent 的终态输出。"""

    status: Literal["ok", "needs_clarification"]
    assistant_note: str = Field(
        default="",
        max_length=120,
        description="给用户的一句中文总结，不超过 80 字；严禁出现具体商品标题、价格或链接",
    )
    clarification: Optional[str] = Field(
        default=None,
        description="status 为 needs_clarification 时，用一句中文说明需要用户澄清什么",
    )
