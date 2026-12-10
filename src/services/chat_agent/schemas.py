"""
PydanticAI 编排层的强类型输入 / 输出。

模型只被允许输出「条件增量」和一段简短说明：商品标题、价格、链接、图片、在售状态
与匹配依据全部来自本地数据库，模型既看不到完整商品列表，也不允许复述或编造。

参数校验刻意做得**宽松**：第三方 OpenAI 兼容接口（MiniMax / DeepSeek 等）经常
输出与 JSON Schema 不完全一致的形态——把 ``keywords`` 写成数组（照抄提示词里
「当前条件」的形状）、把 ``kind`` 写成「内存」、把容量写成 ``"16G"``、把价格写成
``"3000元"``。这些原本会直接触发参数校验失败、消耗工具重试预算，最终以
``Tool 'search_history_tool' exceeded max retries count of N`` 中断整轮对话。
这里用 ``model_validator(mode="before")`` 把常见写法归一化；JSON Schema 不变，
模型看到的仍是严格定义，宽松只发生在服务端。
"""
from __future__ import annotations

import re
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, model_validator

_NUMBER_RE = re.compile(r"[-+]?\d+(?:\.\d+)?")
_UNIT_RE = re.compile(r"[a-z]+|[万千]")

# 容量单位：统一换算成 GB。
_CAPACITY_UNITS = {
    "k": 1024.0,
    "kb": 1024.0,
    "m": 1.0,
    "mb": 1.0,
    "g": 1.0,
    "gb": 1.0,
    "t": 1024.0,
    "tb": 1024.0,
}
# 价格单位：中文口语里的「3k」「2万」。
_PRICE_UNITS = {"k": 1000.0, "千": 1000.0, "w": 10000.0, "万": 10000.0}

# 规格类型的中英文别名。
SPEC_KIND_ALIASES = {
    "memory": "memory",
    "ram": "memory",
    "内存": "memory",
    "内存容量": "memory",
    "运存": "memory",
    "storage": "storage",
    "disk": "storage",
    "ssd": "storage",
    "hdd": "storage",
    "硬盘": "storage",
    "存储": "storage",
    "硬盘容量": "storage",
}


def _split_number(text: str) -> tuple[float, str] | None:
    """从 ``"16GB 内存"`` 这类文本里取出数字和其后的单位。"""
    match = _NUMBER_RE.search(text)
    if not match:
        return None
    return float(match.group()), text[match.end() :].strip()


def coerce_capacity(value: Any) -> Any:
    """``"16G"`` / ``"1TB"`` / ``"512 gb"`` → 以 GB 计的数值；解析不了就原样返回。"""
    if not isinstance(value, str):
        return value
    found = _split_number(value.replace(",", "").replace("，", "").lower())
    if found is None:
        return value
    number, rest = found
    unit_match = _UNIT_RE.match(rest)
    multiplier = _CAPACITY_UNITS.get(unit_match.group()) if unit_match else None
    return number * multiplier if multiplier else number


def coerce_price(value: Any) -> Any:
    """``"3000元"`` / ``"¥3,000"`` / ``"3k"`` → 数值；解析不了就原样返回。"""
    if not isinstance(value, str):
        return value
    found = _split_number(value.replace(",", "").replace("，", "").strip().lower())
    if found is None:
        return value
    number, rest = found
    unit_match = _UNIT_RE.match(rest)
    multiplier = _PRICE_UNITS.get(unit_match.group()) if unit_match else None
    return number * multiplier if multiplier else number


def coerce_spec_kind(value: Any) -> Any:
    """把「内存」「硬盘」「ram」等写法归一成 ``memory`` / ``storage``。"""
    if isinstance(value, str):
        return SPEC_KIND_ALIASES.get(value.strip().lower(), value)
    return value


def coerce_str_list(value: Any) -> Any:
    """``None`` → ``[]``，单个字符串 → 单元素列表。"""
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    return value


def _as_dict(data: Any) -> dict | None:
    return dict(data) if isinstance(data, dict) else None


class KeywordConditionModel(BaseModel):
    """一条文字类条件：任一候选写法命中即满足，排除写法出现即不计入。"""

    label: str = Field(description="简短的中文条件名，例如「机型 MacBook Air M1」")
    phrases: list[str] = Field(description="商品标题里可能出现的写法，用小写")
    exclude: list[str] = Field(default_factory=list, description="出现即排除的写法")

    @model_validator(mode="before")
    @classmethod
    def _lenient(cls, data: Any) -> Any:
        payload = _as_dict(data)
        if payload is None:
            return data
        for key in ("phrases", "exclude"):
            if key in payload:
                payload[key] = coerce_str_list(payload[key])
        label = payload.get("label")
        phrases = payload.get("phrases")
        # 缺 label 时用第一条写法兜底；缺 phrases 时用 label 兜底。
        if (not isinstance(label, str) or not label.strip()) and isinstance(phrases, list):
            first = next((item for item in phrases if isinstance(item, str) and item.strip()), None)
            if first:
                payload["label"] = first.strip()
        if not phrases and isinstance(label, str) and label.strip():
            payload["phrases"] = [label.strip().lower()]
        return payload


class KeywordDeltaModel(BaseModel):
    add: list[KeywordConditionModel] = Field(default_factory=list)
    remove: list[str] = Field(default_factory=list, description="要取消的条件名")

    @model_validator(mode="before")
    @classmethod
    def _lenient(cls, data: Any) -> Any:
        # 模型最容易犯的错：照抄「当前条件」里的数组形状。
        if isinstance(data, list):
            return {"add": data}
        payload = _as_dict(data)
        if payload is None:
            return data
        if isinstance(payload.get("add"), dict):
            payload["add"] = [payload["add"]]
        remove = payload.get("remove")
        if isinstance(remove, (str, dict)):
            remove = [remove]
        if isinstance(remove, list):
            payload["remove"] = [
                item.get("label") if isinstance(item, dict) else item for item in remove
            ]
        return payload


class SpecConditionModel(BaseModel):
    kind: Literal["memory", "storage"]
    value: float = Field(gt=0, description="以 GB 计，1TB 按 1024 计算")

    @model_validator(mode="before")
    @classmethod
    def _lenient(cls, data: Any) -> Any:
        payload = _as_dict(data)
        if payload is None:
            return data
        if "kind" in payload:
            payload["kind"] = coerce_spec_kind(payload["kind"])
        if "value" in payload:
            payload["value"] = coerce_capacity(payload["value"])
        return payload


class SpecDeltaModel(BaseModel):
    add: list[SpecConditionModel] = Field(default_factory=list)
    remove: list[Literal["memory", "storage"]] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _lenient(cls, data: Any) -> Any:
        if isinstance(data, list):
            return {"add": data}
        payload = _as_dict(data)
        if payload is None:
            return data
        if isinstance(payload.get("add"), dict):
            payload["add"] = [payload["add"]]
        remove = payload.get("remove")
        if isinstance(remove, (str, dict)):
            remove = [remove]
        if isinstance(remove, list):
            payload["remove"] = [
                coerce_spec_kind(item.get("kind") if isinstance(item, dict) else item)
                for item in remove
            ]
        return payload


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

    @model_validator(mode="before")
    @classmethod
    def _lenient(cls, data: Any) -> Any:
        payload = _as_dict(data)
        if payload is None:
            return data
        for key in ("min_price", "max_price"):
            if key in payload:
                payload[key] = coerce_price(payload[key])
        return payload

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
