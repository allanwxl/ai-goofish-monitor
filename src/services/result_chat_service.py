"""
对话找商品：把用户的自然语言转成对检索条件的修改，再查询历史商品库。

模型只负责理解「这一轮新增、修改或取消了哪些条件」，输出一个**条件增量**；
后端校验增量、套用到上一轮条件上，再交给 ``history_search_service`` 做参数化查询。
商品标题、价格、链接和匹配依据全部来自查询结果，模型不生成任何商品信息。

出错时（模型未配置、超时、输出无法解析、数据库读取失败）抛出 ``ResultChatError``，
接口原样返回错误，调用方保留上一轮条件并提示重试。需要用户澄清的要求走
``ClarificationNeeded``，同样不改动上一轮条件。
"""
from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import logging
import os
from typing import Any

from src.infrastructure.external.ai_client import AIClient
from src.services.ai_response_parser import (
    AIResponseTruncatedError,
    EmptyAIResponseError,
    parse_ai_response_json,
)
from src.services.chat_agent.deps import compute_condition_diff
from src.services.history_search_service import (
    DEFAULT_SORT_BY,
    DEFAULT_SORT_ORDER,
    SPEC_KINDS,
    describe_conditions,
    list_history_task_names,
    search_history_items,
)


logger = logging.getLogger(__name__)

# 解析一轮对话的输出预算：条件增量很短，不需要商品分析那样的大预算。
CHAT_MAX_OUTPUT_TOKENS = 8192
DEFAULT_MODEL_TIMEOUT_SECONDS = 60.0
MAX_KEYWORDS = 20
MAX_SPECS = 10
MAX_PHRASES = 12
MAX_LABEL_LENGTH = 40

DEFAULT_CONDITIONS: dict[str, Any] = {
    "task_name": None,
    "min_price": None,
    "max_price": None,
    "include_hidden": False,
    "keywords": [],
    "specs": [],
}

SYSTEM_PROMPT = """你把用户对二手商品的查找要求，转换成对「当前检索条件」的修改。
商品来自监控任务已经抓取并保存的历史记录；你只负责整理条件，不负责、也不能编造任何商品。

只输出一个 JSON 对象，不要输出解释或 Markdown 代码块。

## 输出字段（只输出本轮发生变化的字段，没有变化的字段不要输出）

- "task_name"：字符串或 null。用户指定了某个监控任务时，从「可选任务名」中原样选择一个；
  用户取消任务限定时输出 null。
- "min_price" / "max_price"：数字（单位：元）或 null。取消价格限制时输出 null。
  「3000 元以内」「不超过 3000」对应 max_price = 3000。
- "include_hidden"：true / false。默认不显示已隐藏的商品；仅当用户明确要求查看隐藏商品时输出 true，
  明确要求不再查看时输出 false。
- "only_available"：true / false。默认不限制；仅当用户明确要求只看仍在售的商品时输出 true。
- "keywords"：机型、品牌、颜色、版本、成色、屏幕尺寸等文字要求的增减，格式：
  {"add": [{"label": "简短的中文条件名，例如 机型 MacBook Air M1", "phrases": ["商品标题里可能出现的写法", "..."], "exclude": ["出现即排除的写法"]}], "remove": ["要取消的条件名"]}
  phrases 里的写法用小写，任意一条命中即满足；同一 label 再次出现在 add 里表示替换该条件。
  内存、硬盘容量不要写在这里，用 specs。
- "specs"：内存 / 硬盘容量的增减，格式：
  {"add": [{"kind": "memory 或 storage", "value": 以 GB 计的数值}], "remove": [{"kind": "memory 或 storage"}]}
  1TB 按 1024 计算。
- "reset"：仅当用户明确要求重新开始、清空全部条件时输出 true。
- "clarification"：当要求含糊、无法判断要找什么，或用户指定的任务不在「可选任务名」里时，
  用一句中文写清楚需要用户澄清什么，此时不要输出其它字段。

## 注意

- 用户会连续追问，新条件要叠加在「当前条件」上；只有被明确替换或取消的条件才改动。
- 价格、任务、是否包含隐藏商品、内存、硬盘等条件互相独立，修改其中一个不要动其它条件。
- 没有任何变化时输出 {}。

输出示例：
{"max_price": 3000, "keywords": {"add": [{"label": "机型 MacBook Air M1", "phrases": ["macbook air m1"], "exclude": []}]}}
{"specs": {"add": [{"kind": "memory", "value": 16}], "remove": []}}
{"task_name": "笔记本"}
{"include_hidden": true}
{"max_price": 3500}
{"clarification": "你想找哪一类商品？"}"""


class ResultChatError(Exception):
    """对话找商品暂时无法完成，调用方应保留上一轮条件并提示重试。"""

    def __init__(self, message: str, reason: str, status_code: int = 503):
        super().__init__(message)
        self.reason = reason
        self.status_code = status_code


class InvalidModelOutput(ResultChatError):
    """模型输出不是可用的条件增量。"""

    def __init__(self, detail: str = ""):
        message = "模型返回的条件无法识别，请重试。" + (f"（{detail}）" if detail else "")
        super().__init__(message, "model_invalid_output", 502)


class ClarificationNeeded(Exception):
    """要求含糊或无法核实，需要用户澄清；条件保持不变。"""

    def __init__(self, clarification: str):
        super().__init__(clarification)
        self.clarification = clarification


# ── 条件校验 ────────────────────────────────────────────────────────────


def default_conditions() -> dict[str, Any]:
    return copy.deepcopy(DEFAULT_CONDITIONS)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _normalize_string_list(values: Any, *, limit: int) -> list[str]:
    if values is None:
        return []
    if not isinstance(values, list):
        raise ValueError("必须是字符串列表")
    result: list[str] = []
    for value in values:
        if not isinstance(value, str):
            raise ValueError("列表里只能包含字符串")
        text = value.strip().lower()
        if text and text not in result:
            result.append(text)
    return result[:limit]


def _normalize_keyword(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("关键词条件必须是对象")
    label = raw.get("label")
    if not isinstance(label, str) or not label.strip():
        raise ValueError("关键词条件缺少 label")
    phrases = _normalize_string_list(raw.get("phrases"), limit=MAX_PHRASES)
    if not phrases:
        raise ValueError(f"关键词条件「{label.strip()}」缺少可匹配的写法")
    return {
        "label": label.strip()[:MAX_LABEL_LENGTH],
        "phrases": phrases,
        "exclude": _normalize_string_list(raw.get("exclude"), limit=MAX_PHRASES),
    }


def _normalize_spec(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("规格条件必须是对象")
    kind = raw.get("kind")
    value = raw.get("value")
    if kind not in SPEC_KINDS or not _is_number(value) or value <= 0:
        raise ValueError(f"规格条件无效：{raw}")
    return {"kind": kind, "value": float(value)}


def _normalize_price(value: Any, field: str) -> float | None:
    if value is None:
        return None
    if not _is_number(value) or value < 0:
        raise ValueError(f"{field} 必须是非负数字")
    return float(value)


def normalize_conditions(raw: dict[str, Any] | None) -> dict[str, Any]:
    """校验并规范化一份完整的检索条件；不合法时抛 ValueError。"""
    if raw is None:
        return default_conditions()
    if not isinstance(raw, dict):
        raise ValueError("条件必须是对象")

    task_name = raw.get("task_name")
    if task_name is not None and (not isinstance(task_name, str) or not task_name.strip()):
        raise ValueError("task_name 必须是字符串或 null")

    include_hidden = raw.get("include_hidden", False)
    if not isinstance(include_hidden, bool):
        raise ValueError("include_hidden 必须是布尔值")

    only_available = raw.get("only_available", False)
    if not isinstance(only_available, bool):
        raise ValueError("only_available 必须是布尔值")

    keywords_raw = raw.get("keywords") or []
    specs_raw = raw.get("specs") or []
    if not isinstance(keywords_raw, list) or not isinstance(specs_raw, list):
        raise ValueError("keywords / specs 必须是列表")

    conditions = {
        "task_name": task_name.strip() if task_name else None,
        "min_price": _normalize_price(raw.get("min_price"), "min_price"),
        "max_price": _normalize_price(raw.get("max_price"), "max_price"),
        "include_hidden": include_hidden,
        "keywords": [_normalize_keyword(item) for item in keywords_raw][:MAX_KEYWORDS],
        "specs": [_normalize_spec(item) for item in specs_raw][:MAX_SPECS],
    }
    # only_available 为 False 时不写进序列化结果，保持与既有 conditions 结构完全一致。
    if only_available:
        conditions["only_available"] = True
    _ensure_price_range(conditions)
    return conditions


def _ensure_price_range(conditions: dict[str, Any]) -> None:
    min_price = conditions.get("min_price")
    max_price = conditions.get("max_price")
    if min_price is not None and max_price is not None and min_price > max_price:
        raise ClarificationNeeded(
            f"价格区间矛盾：最低价 {min_price:g} 元高于最高价 {max_price:g} 元，请重新说明预算。"
        )


# ── 应用条件增量 ────────────────────────────────────────────────────────


def _match_task_name(name: str, task_names: list[str]) -> str | None:
    for candidate in task_names:
        if candidate.lower() == name.lower():
            return candidate
    return None


def _apply_list_delta(
    current: list[dict[str, Any]],
    delta_value: Any,
    *,
    key_field: str,
    normalize_item,
    limit: int,
) -> list[dict[str, Any]]:
    if not isinstance(delta_value, dict):
        raise ValueError("增减条件必须是 {add, remove} 对象")
    add = delta_value.get("add") or []
    remove = delta_value.get("remove") or []
    if not isinstance(add, list) or not isinstance(remove, list):
        raise ValueError("add / remove 必须是列表")

    removed_keys = set()
    for entry in remove:
        if isinstance(entry, dict):
            entry = entry.get(key_field)
        if isinstance(entry, str) and entry.strip():
            removed_keys.add(entry.strip().lower())

    result = [item for item in current if str(item[key_field]).lower() not in removed_keys]
    for raw in add:
        item = normalize_item(raw)
        # 同名条件再次出现表示替换，而不是叠加。
        result = [old for old in result if str(old[key_field]).lower() != str(item[key_field]).lower()]
        result.append(item)
    return result[:limit]


def apply_delta(
    conditions: dict[str, Any],
    delta: dict[str, Any],
    *,
    task_names: list[str] | None = None,
) -> dict[str, Any]:
    """把模型给出的条件增量套用到上一轮条件上，返回新的完整条件。

    增量里没有出现的字段保持不变；``task_name`` / 价格写 ``null`` 表示取消该条件。
    """
    if not isinstance(delta, dict):
        raise InvalidModelOutput("增量不是对象")
    names = task_names or []
    next_conditions = normalize_conditions(conditions)

    if delta.get("reset") is True:
        next_conditions = default_conditions()

    if "task_name" in delta:
        task_name = delta["task_name"]
        if task_name is None:
            next_conditions["task_name"] = None
        elif isinstance(task_name, str) and task_name.strip():
            name = task_name.strip()
            matched = _match_task_name(name, names)
            if matched is None:
                if names:
                    preview = "、".join(names[:20]) + ("等" if len(names) > 20 else "")
                    raise ClarificationNeeded(
                        f"历史记录里没有名为「{name}」的任务。目前可以指定的任务：{preview}。"
                    )
                raise ClarificationNeeded("历史记录里还没有任何任务保存过商品。")
            next_conditions["task_name"] = matched
        else:
            raise InvalidModelOutput("task_name 类型错误")

    if "min_price" in delta:
        next_conditions["min_price"] = _normalize_price(delta["min_price"], "min_price")
    if "max_price" in delta:
        next_conditions["max_price"] = _normalize_price(delta["max_price"], "max_price")
    if "include_hidden" in delta:
        if not isinstance(delta["include_hidden"], bool):
            raise InvalidModelOutput("include_hidden 类型错误")
        next_conditions["include_hidden"] = delta["include_hidden"]
    if "only_available" in delta:
        if not isinstance(delta["only_available"], bool):
            raise InvalidModelOutput("only_available 类型错误")
        if delta["only_available"]:
            next_conditions["only_available"] = True
        else:
            next_conditions.pop("only_available", None)

    if "keywords" in delta:
        next_conditions["keywords"] = _apply_list_delta(
            next_conditions["keywords"],
            delta["keywords"],
            key_field="label",
            normalize_item=_normalize_keyword,
            limit=MAX_KEYWORDS,
        )
    if "specs" in delta:
        next_conditions["specs"] = _apply_list_delta(
            next_conditions["specs"],
            delta["specs"],
            key_field="kind",
            normalize_item=_normalize_spec,
            limit=MAX_SPECS,
        )

    _ensure_price_range(next_conditions)
    return next_conditions


# ── 模型解析 ────────────────────────────────────────────────────────────


def _model_timeout_seconds() -> float:
    raw = os.getenv("CHAT_MODEL_TIMEOUT_SECONDS")
    try:
        value = float(raw) if raw not in (None, "") else DEFAULT_MODEL_TIMEOUT_SECONDS
    except ValueError:
        value = DEFAULT_MODEL_TIMEOUT_SECONDS
    return value if value > 0 else DEFAULT_MODEL_TIMEOUT_SECONDS


def build_prompt(message: str, conditions: dict[str, Any], task_names: list[str]) -> str:
    return (
        "【当前条件】\n"
        f"{json.dumps(conditions, ensure_ascii=False)}\n\n"
        "【可选任务名】\n"
        f"{('、'.join(task_names)) or '（暂无）'}\n\n"
        "【用户本轮消息】\n"
        f"{message}"
    )


async def interpret_message(
    message: str,
    conditions: dict[str, Any],
    task_names: list[str],
    *,
    ai_client: AIClient | None = None,
) -> dict[str, Any]:
    """调用已配置的模型，把本轮消息解析成条件增量。"""
    client = ai_client
    owns_client = False
    if client is None:
        client = AIClient()
        owns_client = True

    try:
        if not client.is_available():
            client.refresh()
        if not client.is_available():
            raise ResultChatError(
                "AI 模型未配置，无法理解查找要求。请在系统设置或 .env 中配置模型。",
                "model_unavailable",
            )

        try:
            text = await asyncio.wait_for(
                client._call_ai(
                    [
                        {"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "user", "content": build_prompt(message, conditions, task_names)},
                    ],
                    temperature=0.1,
                    max_output_tokens=CHAT_MAX_OUTPUT_TOKENS,
                    enable_json_output=True,
                ),
                timeout=_model_timeout_seconds(),
            )
        except asyncio.TimeoutError:
            raise ResultChatError("模型响应超时，请重试。", "model_timeout", 504)
        except (EmptyAIResponseError, AIResponseTruncatedError) as exc:
            logger.warning("对话找商品：模型没有返回完整内容: %s", exc)
            raise InvalidModelOutput("模型没有返回完整内容")
        except ResultChatError:
            raise
        except Exception as exc:
            logger.warning("对话找商品：模型调用失败: %s", exc)
            raise ResultChatError(f"模型调用失败，请重试。", "model_error", 502)

        if not isinstance(text, str) or not text.strip():
            raise InvalidModelOutput("模型返回了空内容")
        try:
            payload = parse_ai_response_json(text)
        except (ValueError, TypeError) as exc:
            raise InvalidModelOutput(str(exc))
        if not isinstance(payload, dict):
            raise InvalidModelOutput("输出不是 JSON 对象")
        return payload
    finally:
        if owns_client:
            try:
                await client.close()
            except Exception as exc:  # 关闭失败不影响主流程
                logger.debug("关闭 AI 客户端失败: %s", exc)


# ── 一轮完整对话 ────────────────────────────────────────────────────────


def _clarification_response(conditions: dict[str, Any], clarification: str) -> dict[str, Any]:
    return {
        "status": "needs_clarification",
        "clarification": clarification,
        "conditions": conditions,
        "condition_labels": describe_conditions(conditions),
        "total_items": None,
        "page": 1,
        "limit": 0,
        "items": [],
        "assistant_note": None,
        "condition_diff": [],
    }


async def handle_chat(
    *,
    message: str,
    conditions: dict[str, Any] | None,
    page: int = 1,
    limit: int = 20,
    sort_by: str = DEFAULT_SORT_BY,
    sort_order: str = DEFAULT_SORT_ORDER,
    ai_client: AIClient | None = None,
) -> dict[str, Any]:
    """处理一轮对话：解析条件变化 → 检索历史商品。

    ``message`` 为空表示不调用模型，只按给定条件重新查询（翻页、切换排序）。
    需要澄清时返回 ``status = "needs_clarification"``，条件与上一轮一致。
    """
    previous = normalize_conditions(conditions)
    current = previous
    text = (message or "").strip()

    if text and _should_use_agent(ai_client):
        from src.services.chat_agent.agent import run_agent_chat

        task_names = await list_history_task_names()
        try:
            return await run_agent_chat(
                message=text,
                conditions=previous,
                task_names=task_names,
                page=page,
                limit=limit,
                sort_by=sort_by,
                sort_order=sort_order,
            )
        except ResultChatError as exc:
            if not _agent_fallback_enabled() or exc.reason == "model_unavailable":
                raise
            # Agent 编排失败（多半是模型参数格式不对）时退回成熟的直连链路，
            # 而不是把 502 甩给用户；两套链路用的是同一个模型和同一份条件结构。
            logger.warning(
                "对话找商品：Agent 编排失败（%s），回退到直连模型链路: %s", exc.reason, exc
            )

    if text:
        task_names = await list_history_task_names()
        delta = await interpret_message(text, current, task_names, ai_client=ai_client)
        clarification = delta.get("clarification")
        if isinstance(clarification, str) and clarification.strip():
            return _clarification_response(current, clarification.strip())
        try:
            current = apply_delta(current, delta, task_names=task_names)
        except ClarificationNeeded as exc:
            return _clarification_response(current, exc.clarification)
        except ValueError as exc:
            logger.warning("对话找商品：模型给出的条件无效: %s", exc)
            raise InvalidModelOutput(str(exc))

    result = await search_history_items(
        current,
        page=page,
        limit=limit,
        sort_by=sort_by,
        sort_order=sort_order,
    )
    return {
        "status": "ok",
        "clarification": None,
        "conditions": current,
        "condition_labels": describe_conditions(current),
        "total_items": result["total_items"],
        "page": result["page"],
        "limit": result["limit"],
        "items": result["items"],
        "assistant_note": None,
        "condition_diff": compute_condition_diff(previous, current),
    }


# ── 流式对话 ────────────────────────────────────────────────────────────


def _event(event: str, data: dict[str, Any]) -> dict[str, Any]:
    return {"event": event, "data": data}


async def stream_interpret_message(
    message: str,
    conditions: dict[str, Any],
    task_names: list[str],
    *,
    ai_client: AIClient | None = None,
):
    """流式版 ``interpret_message``：先逐段产出思考过程，最后产出条件增量。

    产出的事件依次为：若干 ``thinking``（模型的推理文字）、可选的 ``stage``
    （输出被截断、正在提高预算重试），以及最后一个 ``delta``（解析后的条件增量）。
    超时按「多久没有收到新的片段」计算，推理过程再长也不会被误判为超时。
    """
    client = ai_client
    owns_client = False
    if client is None:
        client = AIClient()
        owns_client = True

    try:
        if not client.is_available():
            client.refresh()
        if not client.is_available():
            raise ResultChatError(
                "AI 模型未配置，无法理解查找要求。请在系统设置或 .env 中配置模型。",
                "model_unavailable",
            )

        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": build_prompt(message, conditions, task_names)},
        ]
        budget = CHAT_MAX_OUTPUT_TOKENS
        max_attempts = 2
        for attempt in range(max_attempts):
            content_parts: list[str] = []

            # 外层生成器无法在 pump() 内部直接 yield，用队列把思考片段转交出来。
            queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

            async def pump() -> None:
                # 正常结束时放入 None；出错时把异常放进队列，避免外层一直等到超时。
                try:
                    async for part in client.stream_ai(
                        messages,
                        temperature=0.1,
                        max_output_tokens=budget,
                        enable_json_output=True,
                    ):
                        if part.get("reasoning"):
                            await queue.put(_event("thinking", {"text": part["reasoning"]}))
                        if part.get("content"):
                            content_parts.append(part["content"])
                    await queue.put(None)
                except Exception as exc:
                    await queue.put(exc)

            try:
                pump_task = asyncio.create_task(pump())
                while True:
                    item = await asyncio.wait_for(queue.get(), timeout=_model_timeout_seconds())
                    if item is None:
                        break
                    if isinstance(item, Exception):
                        raise item
                    yield item
                await pump_task
            except asyncio.TimeoutError:
                pump_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await pump_task
                raise ResultChatError("模型响应超时，请重试。", "model_timeout", 504)
            except AIResponseTruncatedError:
                if attempt < max_attempts - 1:
                    budget *= 2
                    yield _event("stage", {"stage": "retrying"})
                    continue
                raise InvalidModelOutput("模型输出被截断")
            except (EmptyAIResponseError, InvalidModelOutput) as exc:
                raise InvalidModelOutput(str(exc))
            except ResultChatError:
                raise
            except Exception as exc:
                logger.warning("对话找商品：模型调用失败: %s", exc)
                raise ResultChatError("模型调用失败，请重试。", "model_error", 502)

            text = "".join(content_parts).strip()
            if not text:
                raise InvalidModelOutput("模型返回了空内容")
            try:
                delta = parse_ai_response_json(text)
            except (ValueError, TypeError) as exc:
                raise InvalidModelOutput(str(exc))
            if not isinstance(delta, dict):
                raise InvalidModelOutput("输出不是 JSON 对象")
            yield _event("delta", {"delta": delta})
            return
    finally:
        if owns_client:
            try:
                await client.close()
            except Exception as exc:  # 关闭失败不影响主流程
                logger.debug("关闭 AI 客户端失败: %s", exc)


async def stream_chat(
    *,
    message: str,
    conditions: dict[str, Any] | None,
    page: int = 1,
    limit: int = 20,
    sort_by: str = DEFAULT_SORT_BY,
    sort_order: str = DEFAULT_SORT_ORDER,
    ai_client: AIClient | None = None,
):
    """流式处理一轮对话，产出 SSE 事件（见 ``stream_interpret_message``）。

    事件顺序：``stage``（正在理解条件）→ ``thinking``… → ``stage``（正在检索）
    → ``result``（与 ``handle_chat`` 的返回结构相同）。``message`` 为空时不调用
    模型，直接检索。出错时抛出 ``ResultChatError``，由接口转成 ``error`` 事件。
    """
    previous = normalize_conditions(conditions)
    current = previous
    text = (message or "").strip()

    if text and _should_use_agent(ai_client):
        from src.services.chat_agent.agent import stream_agent_chat

        task_names = await list_history_task_names()
        try:
            async for event in stream_agent_chat(
                message=text,
                conditions=previous,
                task_names=task_names,
                page=page,
                limit=limit,
                sort_by=sort_by,
                sort_order=sort_order,
            ):
                yield event
            return
        except ResultChatError as exc:
            if not _agent_fallback_enabled() or exc.reason == "model_unavailable":
                raise
            # 已经吐过 stage / thinking 事件也没关系：前端只更新阶段文案，
            # 回退链路会重新给出完整的 stage → result 序列。
            logger.warning(
                "对话找商品：Agent 流式编排失败（%s），回退到直连模型链路: %s", exc.reason, exc
            )

    if text:
        yield _event("stage", {"stage": "interpreting"})
        task_names = await list_history_task_names()
        delta: dict[str, Any] | None = None
        async for event in stream_interpret_message(text, current, task_names, ai_client=ai_client):
            if event["event"] == "delta":
                delta = event["data"]["delta"]
            else:
                yield event
        assert delta is not None
        clarification = delta.get("clarification")
        if isinstance(clarification, str) and clarification.strip():
            yield _event("result", _clarification_response(current, clarification.strip()))
            return
        try:
            current = apply_delta(current, delta, task_names=task_names)
        except ClarificationNeeded as exc:
            yield _event("result", _clarification_response(current, exc.clarification))
            return
        except ValueError as exc:
            logger.warning("对话找商品：模型给出的条件无效: %s", exc)
            raise InvalidModelOutput(str(exc))

    yield _event("stage", {"stage": "searching"})
    result = await search_history_items(
        current,
        page=page,
        limit=limit,
        sort_by=sort_by,
        sort_order=sort_order,
    )
    yield _event(
        "result",
        {
            "status": "ok",
            "clarification": None,
            "conditions": current,
            "condition_labels": describe_conditions(current),
            "total_items": result["total_items"],
            "page": result["page"],
            "limit": result["limit"],
            "items": result["items"],
            "assistant_note": None,
            "condition_diff": compute_condition_diff(previous, current),
        },
    )


# ── PydanticAI 编排层路由 ───────────────────────────────────────────────
#
# 只有在「没有任何测试替身介入」时才把一轮对话交给 Agent：显式传入 ai_client、
# 或 interpret_message / stream_interpret_message 被外部替换，都说明调用方要的是
# 原有直连 AIClient 的行为，必须原样回退。
_DEFAULT_INTERPRET_MESSAGE = interpret_message
_DEFAULT_STREAM_INTERPRET_MESSAGE = stream_interpret_message


def _env_flag(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _pydantic_ai_available() -> bool:
    try:
        import pydantic_ai  # noqa: F401
    except Exception:  # 缺依赖或导入期报错都回退到旧链路
        return False
    return True


def _should_use_agent(ai_client: AIClient | None) -> bool:
    if ai_client is not None:
        return False
    if interpret_message is not _DEFAULT_INTERPRET_MESSAGE:
        return False
    if stream_interpret_message is not _DEFAULT_STREAM_INTERPRET_MESSAGE:
        return False
    if not _env_flag("CHAT_USE_PYDANTIC_AI", True):
        return False
    return _pydantic_ai_available()


def _agent_fallback_enabled() -> bool:
    """Agent 编排失败时是否回退到直连 AIClient 链路（默认开）。"""
    return _env_flag("CHAT_AGENT_FALLBACK", True)
