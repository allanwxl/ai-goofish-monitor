"""
对话找商品的 PydanticAI 编排层。

模型只做三件事：理解意图、调用只读工具、生成一句简短说明。商品标题、价格、链接、
图片、在售状态与匹配依据 100% 来自本地 ``data/app.sqlite3``——工具只把精简摘要
交给模型，完整商品明细留在 ``ChatSearchDeps.last_search`` 里，由这里组装成响应。
"""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Any, AsyncIterator, Optional

from pydantic_ai import (
    Agent,
    AgentRunResultEvent,
    ModelRetry,
    PromptedOutput,
    RunContext,
    UsageLimits,
)
from pydantic_ai.exceptions import UnexpectedModelBehavior, UsageLimitExceeded
from pydantic_ai.messages import (
    FunctionToolCallEvent,
    PartDeltaEvent,
    PartStartEvent,
    ThinkingPart,
    ThinkingPartDelta,
)

from src.infrastructure.config.env_manager import env_manager
from src.infrastructure.config.settings import AISettings
from src.services.chat_agent.deps import (
    ChatSearchDeps,
    SearchSnapshot,
    compute_condition_diff,
)
from src.services.chat_agent.model_factory import build_chat_model
from src.services.chat_agent.schemas import ChatAgentOutput, ConditionDeltaModel
from src.services.history_search_service import (
    DEFAULT_SORT_BY,
    DEFAULT_SORT_ORDER,
    HistorySearchError,
    describe_conditions,
    get_price_overview,
    search_history_items,
)
from src.services.result_chat_service import (
    ClarificationNeeded,
    InvalidModelOutput,
    ResultChatError,
    apply_delta,
)


logger = logging.getLogger(__name__)

DEFAULT_MODEL_TIMEOUT_SECONDS = 90.0
MAX_SAMPLE_TITLES = 3

# 重试预算必须和请求上限一起调：参数校验失败每重试一次就要再发一次模型请求，
# 只调 retries 不调 request_limit，错误只会从「exceeded max retries」变成
# 「request_limit exceeded」，用户看到的还是同一句「模型返回的条件无法识别」。
# 正常一轮 2 次请求（工具调用 → 终态），放宽重查 3 次，留 3 次给参数自纠错。
AGENT_RETRIES = 3
CHAT_USAGE_LIMITS = UsageLimits(request_limit=6, tool_calls_limit=4)

SEARCH_TOOL_NAME = "search_history_tool"
PRICE_TOOL_NAME = "get_price_overview_tool"

SYSTEM_PROMPT = """你把用户对二手商品的查找要求，转换成对「当前检索条件」的修改，然后调用工具查询。

商品来自监控任务已经抓取并保存的历史记录。你**不负责、也不能**编造任何商品：
标题、价格、链接、图片都只能来自工具返回的结果，你看不到完整商品列表。

## 你要做的

1. 理解用户本轮想新增、修改或取消哪些条件，调用 `search_history_tool` 提交条件增量。
   增量只填本轮真正变化的字段；没填的字段保持不变；价格 / 任务名传 null 表示取消。
2. 工具返回后，用一句不超过 80 字的中文总结这一轮做了什么（`assistant_note`）。
   总结里**不要**出现具体商品标题、价格或链接。
3. 命中 0 条时，可以放宽**一个**最可能过严的条件再查一次，然后如实说明；不要反复重试。

## 条件怎么填

- `task_name`：只能从「可选任务名」中原样选择；用户取消任务限定时传 null。
- `min_price` / `max_price`：单位元。「3000 元以内」对应 max_price = 3000。
- `include_hidden`：默认不显示已隐藏商品；只有用户明确要求时才设 true。
- `only_available`：用户明确说「只看还在卖的 / 不要已售出的」时设 true。
- `keywords`：机型、品牌、颜色、版本、成色、屏幕尺寸等文字要求。
  必须是 `{"add": [...], "remove": [...]}` 对象，**不要**写成数组。
  phrases 用小写，任意一条命中即满足；同一 label 再次出现表示替换该条件。
  内存、硬盘容量不要写在这里，用 `specs`。
- `specs`：内存 / 硬盘容量，以 GB 计，1TB 按 1024 计算。
  同样必须是 `{"add": [...], "remove": [...]}` 对象；`kind` 只能填 `memory` 或 `storage`，
  `value` 填纯数字（16 而不是 "16G"）。
- `reset`：仅当用户明确要求重新开始、清空全部条件时为 true。

参数示例（照这个形状填）：

```
{"max_price": 3000, "keywords": {"add": [{"label": "机型 MacBook Air M1", "phrases": ["macbook air m1"]}]}}
{"specs": {"add": [{"kind": "memory", "value": 16}], "remove": []}}
{"task_name": "笔记本"}
```

【当前条件】里展示的是**已生效的完整条件**，只用来判断本轮要改什么；
它的 `keywords` / `specs` 是数组形式，那是结果而不是你要提交的结构。

## 需要澄清

要求含糊到无法判断要找什么，或用户指定的任务不在「可选任务名」里时，
把 `status` 设为 `needs_clarification`，并用一句中文写清需要用户澄清什么。

## 行情类问题

用户问「这类大概什么价位」时，调用 `get_price_overview_tool` 取近期价格统计再回答。"""


def _model_timeout_seconds() -> float:
    raw = os.getenv("CHAT_MODEL_TIMEOUT_SECONDS")
    try:
        value = float(raw) if raw not in (None, "") else DEFAULT_MODEL_TIMEOUT_SECONDS
    except ValueError:
        value = DEFAULT_MODEL_TIMEOUT_SECONDS
    return value if value > 0 else DEFAULT_MODEL_TIMEOUT_SECONDS


def load_ai_settings() -> AISettings:
    from dotenv import load_dotenv

    load_dotenv(dotenv_path=env_manager.env_file, override=True)
    return AISettings()


def _ensure_model_available(settings: AISettings) -> None:
    if not settings.is_configured() or not settings.api_key:
        raise ResultChatError(
            "AI 模型未配置，无法理解查找要求。请在系统设置或 .env 中配置模型。",
            "model_unavailable",
        )


def build_user_prompt(message: str, conditions: dict, task_names: list[str]) -> str:
    # 只给模型看人话标签，不给原始 JSON：原始条件里 keywords / specs 是数组，
    # 模型很容易照抄成工具参数的形状（工具要的是 {add, remove}），那会白白消耗重试预算。
    labels = describe_conditions(conditions)
    current = "、".join(labels) if labels else "（暂无任何条件，检索全部未隐藏商品）"
    return (
        "【当前条件】\n"
        f"{current}\n\n"
        "【可选任务名】\n"
        f"{('、'.join(task_names)) or '（暂无）'}\n\n"
        "【用户本轮消息】\n"
        f"{message}"
    )


# ── Agent 定义 ──────────────────────────────────────────────────────────


def build_chat_agent(model: Any, settings: AISettings) -> Agent[ChatSearchDeps, ChatAgentOutput]:
    """按模型能力选择输出方式后构造 Agent。

    第三方 OpenAI 兼容接口（MiniMax / DeepSeek 等）常常不支持原生 json_schema，
    这时退回 ``PromptedOutput``，让模型按提示词输出 JSON 再由 Pydantic 校验。
    """
    output_type: Any = ChatAgentOutput
    if not settings.enable_response_format:
        output_type = PromptedOutput(ChatAgentOutput)

    agent: Agent[ChatSearchDeps, ChatAgentOutput] = Agent(
        model,
        output_type=output_type,
        deps_type=ChatSearchDeps,
        system_prompt=SYSTEM_PROMPT,
        retries=AGENT_RETRIES,
    )

    @agent.tool
    async def search_history_tool(
        ctx: RunContext[ChatSearchDeps], delta: ConditionDeltaModel
    ) -> dict:
        """按条件增量查询历史商品库。

        只提交本轮发生变化的字段。返回的是精简摘要：命中数量、生效条件、价格区间
        和前几条标题；完整商品明细由后端直接写进响应，不经过模型。
        """
        deps = ctx.deps
        try:
            conditions = apply_delta(
                deps.previous_conditions,
                delta.to_delta_dict(),
                task_names=deps.task_names,
            )
        except (ClarificationNeeded, ValueError, ResultChatError) as exc:
            # 条件本身有问题时不要中断整轮：把原因交回模型，让它转成澄清或自行修正。
            return {"error": str(exc)}

        result = await search_history_items(
            conditions,
            page=deps.page,
            limit=deps.limit,
            sort_by=deps.sort_by,
            sort_order=deps.sort_order,
        )
        labels = describe_conditions(conditions)
        deps.search_calls += 1
        if deps.search_calls > 1:
            deps.relaxed = True
        deps.last_search = SearchSnapshot(
            conditions=conditions,
            condition_labels=labels,
            condition_diff=compute_condition_diff(deps.previous_conditions, conditions),
            total_items=result["total_items"],
            page=result["page"],
            limit=result["limit"],
            items=result["items"],
        )

        prices = [item["price"] for item in result["items"] if item.get("price") is not None]
        return {
            "total_items": result["total_items"],
            "condition_labels": labels,
            "price_range": (
                {"min": min(prices), "max": max(prices)} if prices else None
            ),
            "sample_titles": [
                item.get("title") or "" for item in result["items"][:MAX_SAMPLE_TITLES]
            ],
            "hint": "命中 0 条时可尝试放宽单个条件重查一次，或直接如实说明没有匹配的商品",
        }

    @agent.tool
    async def get_price_overview_tool(
        ctx: RunContext[ChatSearchDeps], task_name: Optional[str] = None
    ) -> dict:
        """查询近期价格统计：数量、最低价、最高价、中位数和均价。

        用于回答「这类商品大概什么价位」。不传 task_name 时沿用当前条件的任务限定。
        """
        deps = ctx.deps
        target = task_name or deps.previous_conditions.get("task_name")
        overview = await get_price_overview(target)
        deps.price_overview = overview
        return overview

    @agent.output_validator
    async def validate_output(
        ctx: RunContext[ChatSearchDeps], output: ChatAgentOutput
    ) -> ChatAgentOutput:
        if output.status == "needs_clarification" and not (output.clarification or "").strip():
            raise ModelRetry("需要澄清时必须填写 clarification")
        if output.status == "ok" and ctx.deps.last_search is None:
            raise ModelRetry("返回结果前必须至少调用一次 search_history_tool")
        return output

    return agent


# ── 响应组装 ────────────────────────────────────────────────────────────


def _ok_response(snapshot: SearchSnapshot, output: ChatAgentOutput) -> dict:
    return {
        "status": "ok",
        "clarification": None,
        "conditions": snapshot.conditions,
        "condition_labels": snapshot.condition_labels,
        "total_items": snapshot.total_items,
        "page": snapshot.page,
        "limit": snapshot.limit,
        "items": snapshot.items,
        "assistant_note": output.assistant_note or None,
        "condition_diff": snapshot.condition_diff,
    }


def _clarification_response(deps: ChatSearchDeps, output: ChatAgentOutput) -> dict:
    conditions = deps.previous_conditions
    return {
        "status": "needs_clarification",
        "clarification": (output.clarification or "").strip(),
        "conditions": conditions,
        "condition_labels": describe_conditions(conditions),
        "total_items": None,
        "page": 1,
        "limit": 0,
        "items": [],
        "assistant_note": output.assistant_note or None,
        "condition_diff": [],
    }


def _build_response(deps: ChatSearchDeps, output: ChatAgentOutput) -> dict:
    if output.status == "needs_clarification" or deps.last_search is None:
        return _clarification_response(deps, output)
    return _ok_response(deps.last_search, output)


def _cause_chain(exc: BaseException, limit: int = 4) -> str:
    """把异常链摊平成一行日志：重试超限本身不含原因，真正的原因在 __cause__ 里。"""
    parts: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen and len(parts) < limit:
        seen.add(id(current))
        text = " ".join(str(current).split())[:300]
        parts.append(f"{type(current).__name__}: {text}")
        current = current.__cause__ or current.__context__
    return " <- ".join(parts)


def _short_detail(exc: BaseException) -> str:
    """给用户看的简短原因：只留第一句，去掉 pydantic-ai 的文档链接尾巴。"""
    return str(exc).strip().split(". ")[0].strip()[:120]


def _map_exception(exc: BaseException) -> BaseException:
    """把 Agent 内部异常映射成接口约定的错误类型。"""
    if isinstance(exc, (ResultChatError, HistorySearchError)):
        return exc
    if isinstance(exc, asyncio.TimeoutError):
        return ResultChatError("模型响应超时，请重试。", "model_timeout", 504)
    if isinstance(exc, (UnexpectedModelBehavior, UsageLimitExceeded)):
        # 参数校验失败 / 输出校验失败耗尽重试预算：真正的原因在异常链里，必须记日志，
        # 否则线上只能看到一句「模型返回的条件无法识别」，无从判断模型到底填错了什么。
        logger.warning("对话找商品（Agent）：模型未能给出可用结果: %s", _cause_chain(exc))
        return InvalidModelOutput(_short_detail(exc))
    if isinstance(exc, (ValueError, TypeError)):
        logger.warning("对话找商品（Agent）：结果解析失败: %s", _cause_chain(exc))
        return InvalidModelOutput(_short_detail(exc))
    logger.warning("对话找商品（Agent）：模型调用失败: %s", _cause_chain(exc))
    return ResultChatError("模型调用失败，请重试。", "model_error", 502)


def _new_deps(
    conditions: dict,
    task_names: list[str],
    page: int,
    limit: int,
    sort_by: str,
    sort_order: str,
) -> ChatSearchDeps:
    return ChatSearchDeps(
        previous_conditions=conditions,
        task_names=task_names,
        page=page,
        limit=limit,
        sort_by=sort_by,
        sort_order=sort_order,
    )


# ── 对外入口 ────────────────────────────────────────────────────────────


async def run_agent_chat(
    *,
    message: str,
    conditions: dict,
    task_names: list[str],
    page: int = 1,
    limit: int = 20,
    sort_by: str = DEFAULT_SORT_BY,
    sort_order: str = DEFAULT_SORT_ORDER,
    model: Any = None,
    settings: Optional[AISettings] = None,
) -> dict:
    """非流式跑一轮 Agent 对话，返回与 ``handle_chat`` 相同结构的响应。

    ``model`` / ``settings`` 仅供测试注入离线模型，业务调用不需要传。
    """
    settings = settings or load_ai_settings()
    _ensure_model_available(settings)

    client = None
    if model is None:
        model, client = build_chat_model(settings)
    agent = build_chat_agent(model, settings)
    deps = _new_deps(conditions, task_names, page, limit, sort_by, sort_order)

    try:
        result = await asyncio.wait_for(
            agent.run(
                build_user_prompt(message, conditions, task_names),
                deps=deps,
                usage_limits=CHAT_USAGE_LIMITS,
            ),
            timeout=_model_timeout_seconds(),
        )
    except BaseException as exc:  # noqa: BLE001 - 统一映射成接口约定的错误类型
        raise _map_exception(exc) from exc
    finally:
        if client is not None:
            try:
                await client.close()
            except Exception as close_exc:  # 关闭失败不影响主流程
                logger.debug("关闭 Agent 模型客户端失败: %s", close_exc)

    return _build_response(deps, result.output)


async def stream_agent_chat(
    *,
    message: str,
    conditions: dict,
    task_names: list[str],
    page: int = 1,
    limit: int = 20,
    sort_by: str = DEFAULT_SORT_BY,
    sort_order: str = DEFAULT_SORT_ORDER,
    model: Any = None,
    settings: Optional[AISettings] = None,
) -> AsyncIterator[dict]:
    """流式跑一轮 Agent 对话，产出 ``{"event", "data"}`` 事件。

    事件顺序：``stage(interpreting)`` → ``thinking``… → ``stage(searching)`` →
    （可选 ``stage(relaxing)`` / ``stage(analyzing_price)``）→ ``result``。
    ``model`` / ``settings`` 仅供测试注入离线模型。
    """
    settings = settings or load_ai_settings()
    _ensure_model_available(settings)

    client = None
    if model is None:
        model, client = build_chat_model(settings)
    agent = build_chat_agent(model, settings)
    deps = _new_deps(conditions, task_names, page, limit, sort_by, sort_order)

    yield {"event": "stage", "data": {"stage": "interpreting"}}

    output: Optional[ChatAgentOutput] = None
    try:
        async with agent.run_stream_events(
            build_user_prompt(message, conditions, task_names),
            deps=deps,
            usage_limits=CHAT_USAGE_LIMITS,
        ) as events:
            async for event in events:
                if isinstance(event, AgentRunResultEvent):
                    output = event.result.output
                    continue
                if isinstance(event, PartDeltaEvent):
                    delta = event.delta
                    if isinstance(delta, ThinkingPartDelta) and delta.content_delta:
                        yield {"event": "thinking", "data": {"text": delta.content_delta}}
                    continue
                if isinstance(event, PartStartEvent):
                    # 一段思考的第一个片段会以 PartStartEvent 到达，不补上的话会丢掉开头。
                    part = event.part
                    if isinstance(part, ThinkingPart) and part.content:
                        yield {"event": "thinking", "data": {"text": part.content}}
                    continue
                if isinstance(event, FunctionToolCallEvent):
                    stage = _stage_for_tool_call(event.part.tool_name, deps)
                    if stage:
                        yield {"event": "stage", "data": {"stage": stage}}
    except BaseException as exc:  # noqa: BLE001 - 统一映射成接口约定的错误类型
        raise _map_exception(exc) from exc
    finally:
        if client is not None:
            try:
                await client.close()
            except Exception as close_exc:  # 关闭失败不影响主流程
                logger.debug("关闭 Agent 模型客户端失败: %s", close_exc)

    if output is None:
        raise InvalidModelOutput("模型没有返回结果")
    yield {"event": "result", "data": _build_response(deps, output)}


def _stage_for_tool_call(tool_name: str, deps: ChatSearchDeps) -> str | None:
    if tool_name == SEARCH_TOOL_NAME:
        # 第二次及以后的检索说明模型在放宽条件重查。
        return "searching" if deps.search_calls == 0 else "relaxing"
    if tool_name == PRICE_TOOL_NAME:
        return "analyzing_price"
    return None
