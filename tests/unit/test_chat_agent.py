"""PydanticAI 编排层的全离线单测：用 FunctionModel 驱动，不发起任何网络请求。"""
import asyncio
import json
from types import SimpleNamespace

import pytest
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import DeltaThinkingPart, DeltaToolCall, FunctionModel

from src.infrastructure.persistence.sqlite_bootstrap import bootstrap_sqlite_storage
from src.services.chat_agent import agent as chat_agent
from src.services.chat_agent.schemas import ChatAgentOutput
from src.services.result_chat_service import (
    InvalidModelOutput,
    default_conditions,
    normalize_conditions,
)
from src.services.result_storage_service import save_result_record


TASK_NAMES = ["笔记本", "苹果设备"]


def _record(item_id, task_name, price, title):
    return {
        "爬取时间": f"2026-01-02T09:0{item_id}:00",
        "搜索关键字": task_name,
        "任务名称": task_name,
        "商品信息": {
            "商品ID": str(item_id),
            "商品标题": title,
            "商品链接": f"https://www.goofish.com/item?id={item_id}",
            "当前售价": price,
        },
        "卖家信息": {"卖家昵称": "卖家"},
        "ai_analysis": {"analysis_source": "ai", "is_recommended": True, "reason": "ok"},
    }


SEED = [
    _record(1, "笔记本", "¥3000", "MacBook Air M1 16GB 内存"),
    _record(2, "苹果设备", "¥2800", "MacBook Air M1 16GB 内存"),
    _record(3, "笔记本", "¥2600", "MacBook Air M1 256GB 硬盘"),
    _record(4, "笔记本", "¥3300", "MacBook Air M1 16GB 内存"),
]


@pytest.fixture()
def seeded_db(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    bootstrap_sqlite_storage()
    for record in SEED:
        asyncio.run(save_result_record(record, record["搜索关键字"]))
    return tmp_path


def _settings(enable_response_format: bool = True):
    return SimpleNamespace(
        enable_response_format=enable_response_format,
        api_key="test-key",
        base_url="http://localhost",
        model_name="test-model",
        proxy_url=None,
        is_configured=lambda: True,
    )


def _tool_calls(messages):
    """把历史消息里已经发出过的工具调用按顺序取出来（工具返回值不算）。"""
    names = []
    for message in messages:
        for part in getattr(message, "parts", []):
            if isinstance(part, ToolCallPart):
                names.append(part.tool_name)
    return names


def _final_part(info, payload: dict):
    """按 Agent 的输出方式产出终态：原生结构化输出用工具调用，否则用 JSON 文本。"""
    if info.output_tools:
        return ToolCallPart(info.output_tools[0].name, payload)
    return TextPart(json.dumps(payload, ensure_ascii=False))


def _scripted_model(steps):
    """steps: 每一步要么是 {"tool": name, "args": {...}}，要么是 {"output": {...}}。"""

    def fn(messages, info):
        index = len(_tool_calls(messages))
        step = steps[min(index, len(steps) - 1)]
        if "tool" in step:
            return ModelResponse(parts=[ToolCallPart(step["tool"], step.get("args", {}))])
        return ModelResponse(parts=[_final_part(info, step["output"])])

    return FunctionModel(fn)


def _run(model, *, message="3000 以内的 MacBook Air M1", conditions=None, **kwargs):
    return asyncio.run(
        chat_agent.run_agent_chat(
            message=message,
            conditions=normalize_conditions(conditions),
            task_names=TASK_NAMES,
            model=model,
            settings=_settings(),
            **kwargs,
        )
    )


async def _collect(agen):
    return [event async for event in agen]


# ── 正常单轮 ────────────────────────────────────────────────────────────


def test_single_tool_call_returns_real_database_items(seeded_db):
    model = _scripted_model(
        [
            {
                "tool": chat_agent.SEARCH_TOOL_NAME,
                "args": {
                    "max_price": 3000,
                    "keywords": {
                        "add": [
                            {"label": "机型 MacBook Air M1", "phrases": ["macbook air m1"]}
                        ]
                    },
                },
            },
            {"output": {"status": "ok", "assistant_note": "已按 3000 元预算和机型筛选。"}},
        ]
    )

    response = _run(model)

    assert response["status"] == "ok"
    assert sorted(item["item_id"] for item in response["items"]) == ["1", "2", "3"]
    # 商品字段必须来自数据库，而不是模型。
    item = next(entry for entry in response["items"] if entry["item_id"] == "1")
    assert item["title"] == "MacBook Air M1 16GB 内存"
    assert item["price"] == 3000
    assert item["link"] == "https://www.goofish.com/item?id=1"
    assert response["assistant_note"] == "已按 3000 元预算和机型筛选。"
    assert response["condition_diff"] == [
        {"op": "add", "label": "价格 ≤ 3000 元"},
        {"op": "add", "label": "机型 MacBook Air M1"},
    ]
    assert response["conditions"]["max_price"] == 3000.0


def test_condition_diff_reports_updates_not_remove_plus_add(seeded_db):
    model = _scripted_model(
        [
            {"tool": chat_agent.SEARCH_TOOL_NAME, "args": {"max_price": 3000}},
            {"output": {"status": "ok", "assistant_note": "先看 3000 以内。"}},
        ]
    )
    first = _run(model)

    model = _scripted_model(
        [
            {"tool": chat_agent.SEARCH_TOOL_NAME, "args": {"max_price": 3500}},
            {"output": {"status": "ok", "assistant_note": "预算放宽到 3500。"}},
        ]
    )
    second = _run(model, conditions=first["conditions"])

    assert second["condition_diff"] == [{"op": "update", "label": "价格 ≤ 3500 元"}]


def test_zero_results_trigger_one_relaxed_retry(seeded_db):
    model = _scripted_model(
        [
            {"tool": chat_agent.SEARCH_TOOL_NAME, "args": {"max_price": 500}},
            {"tool": chat_agent.SEARCH_TOOL_NAME, "args": {"max_price": 3000}},
            {"output": {"status": "ok", "assistant_note": "500 元没有，已放宽到 3000 元。"}},
        ]
    )

    response = _run(model)
    assert response["status"] == "ok"
    assert response["total_items"] == 3
    assert response["conditions"]["max_price"] == 3000.0


def test_price_overview_tool_answers_market_questions(seeded_db):
    model = _scripted_model(
        [
            {"tool": chat_agent.PRICE_TOOL_NAME, "args": {"task_name": "笔记本"}},
            {"tool": chat_agent.SEARCH_TOOL_NAME, "args": {}},
            {"output": {"status": "ok", "assistant_note": "这类机器近期集中在 2600–3300 元。"}},
        ]
    )

    response = _run(model, message="这类大概什么价位")
    assert response["status"] == "ok"
    assert response["total_items"] == 4


def test_clarification_keeps_previous_conditions(seeded_db):
    model = _scripted_model(
        [{"output": {"status": "needs_clarification", "clarification": "你想找哪一类商品？"}}]
    )
    previous = dict(default_conditions(), max_price=3000)

    response = _run(model, message="随便看看", conditions=previous)
    assert response["status"] == "needs_clarification"
    assert response["clarification"] == "你想找哪一类商品？"
    assert response["conditions"]["max_price"] == 3000.0
    assert response["items"] == [] and response["total_items"] is None


def test_unknown_task_name_is_reported_back_to_the_model(seeded_db):
    """apply_delta 抛 ClarificationNeeded 时，工具把原因交回模型而不是中断整轮。"""
    model = _scripted_model(
        [
            {"tool": chat_agent.SEARCH_TOOL_NAME, "args": {"task_name": "不存在的任务"}},
            {
                "output": {
                    "status": "needs_clarification",
                    "clarification": "历史记录里没有这个任务。",
                }
            },
        ]
    )

    response = _run(model, message="只看手机任务")
    assert response["status"] == "needs_clarification"
    assert "没有这个任务" in response["clarification"]


# ── 输出校验 ────────────────────────────────────────────────────────────


def test_output_without_tool_call_is_rejected(seeded_db):
    model = _scripted_model([{"output": {"status": "ok", "assistant_note": "好的"}}])

    with pytest.raises(InvalidModelOutput):
        _run(model)


def test_clarification_without_text_is_rejected(seeded_db):
    model = _scripted_model([{"output": {"status": "needs_clarification"}}])

    with pytest.raises(InvalidModelOutput):
        _run(model)


def test_contradictory_price_range_is_rejected(seeded_db):
    model = _scripted_model(
        [
            {"tool": chat_agent.SEARCH_TOOL_NAME, "args": {"min_price": 4000, "max_price": 1000}},
            {"output": {"status": "ok", "assistant_note": "已筛选"}},
        ]
    )

    with pytest.raises(InvalidModelOutput):
        _run(model)


# ── 流式事件 ────────────────────────────────────────────────────────────


def _stream_model(steps):
    """流式版脚本：先吐思考片段，再吐工具调用 / 最终输出。

    思考片段和工具调用在同一次响应里是**两个不同的 part**，索引必须分开，
    否则 pydantic-ai 会认为工具调用要覆盖掉已有的思考片段。
    """

    async def stream_fn(messages, info):
        index = len(_tool_calls(messages))
        step = steps[min(index, len(steps) - 1)]
        yield {0: DeltaThinkingPart(content="先看预算，")}
        yield {0: DeltaThinkingPart(content="再定机型。")}
        if "tool" in step:
            yield {
                1: DeltaToolCall(
                    name=step["tool"], json_args=json.dumps(step.get("args", {}))
                )
            }
            return
        if info.output_tools:
            yield {
                1: DeltaToolCall(
                    name=info.output_tools[0].name,
                    json_args=json.dumps(step["output"]),
                )
            }
        else:
            yield json.dumps(step["output"], ensure_ascii=False)

    return FunctionModel(stream_function=stream_fn)


def test_stream_event_order(seeded_db):
    model = _stream_model(
        [
            {"tool": chat_agent.SEARCH_TOOL_NAME, "args": {"max_price": 3000}},
            {"output": {"status": "ok", "assistant_note": "已按预算筛选。"}},
        ]
    )

    events = asyncio.run(
        _collect(
            chat_agent.stream_agent_chat(
                message="3000 以内",
                conditions=default_conditions(),
                task_names=TASK_NAMES,
                model=model,
                settings=_settings(),
            )
        )
    )

    names = [event["event"] for event in events]
    assert names[0] == "stage" and events[0]["data"]["stage"] == "interpreting"
    assert names[-1] == "result"
    assert "thinking" in names

    first_thinking = names.index("thinking")
    searching = next(
        index
        for index, event in enumerate(events)
        if event["event"] == "stage" and event["data"]["stage"] == "searching"
    )
    assert first_thinking < searching, "思考过程必须先于检索阶段到达"
    assert "".join(e["data"]["text"] for e in events[: searching] if e["event"] == "thinking") == (
        "先看预算，再定机型。"
    )

    result = events[-1]["data"]
    assert result["status"] == "ok" and result["total_items"] == 3
    assert result["assistant_note"] == "已按预算筛选。"


def test_stream_reports_relaxing_stage_on_second_search(seeded_db):
    model = _stream_model(
        [
            {"tool": chat_agent.SEARCH_TOOL_NAME, "args": {"max_price": 500}},
            {"tool": chat_agent.SEARCH_TOOL_NAME, "args": {"max_price": 3000}},
            {"output": {"status": "ok", "assistant_note": "已放宽预算重查。"}},
        ]
    )

    events = asyncio.run(
        _collect(
            chat_agent.stream_agent_chat(
                message="500 以内",
                conditions=default_conditions(),
                task_names=TASK_NAMES,
                model=model,
                settings=_settings(),
            )
        )
    )

    stages = [e["data"]["stage"] for e in events if e["event"] == "stage"]
    assert stages == ["interpreting", "searching", "relaxing"]
    assert events[-1]["data"]["total_items"] == 3


def test_stream_reports_price_stage(seeded_db):
    model = _stream_model(
        [
            {"tool": chat_agent.PRICE_TOOL_NAME, "args": {}},
            {"tool": chat_agent.SEARCH_TOOL_NAME, "args": {}},
            {"output": {"status": "ok", "assistant_note": "已给出价格区间。"}},
        ]
    )

    events = asyncio.run(
        _collect(
            chat_agent.stream_agent_chat(
                message="大概什么价位",
                conditions=default_conditions(),
                task_names=TASK_NAMES,
                model=model,
                settings=_settings(),
            )
        )
    )

    stages = [e["data"]["stage"] for e in events if e["event"] == "stage"]
    assert stages == ["interpreting", "analyzing_price", "searching"]


def test_prompted_output_fallback_still_validates(seeded_db):
    """模型不支持原生结构化输出时走 PromptedOutput，校验规则不能被绕过。"""
    model = _scripted_model([{"output": {"status": "ok", "assistant_note": "好的"}}])

    with pytest.raises(InvalidModelOutput):
        asyncio.run(
            chat_agent.run_agent_chat(
                message="随便看看",
                conditions=default_conditions(),
                task_names=TASK_NAMES,
                model=model,
                settings=_settings(enable_response_format=False),
            )
        )


def test_agent_output_schema_rejects_fabricated_product_fields():
    """终态结构里没有商品字段，模型没有地方塞编造的商品。"""
    fields = set(ChatAgentOutput.model_fields)
    assert fields == {"status", "assistant_note", "clarification"}


# ── 参数容错与重试预算 ──────────────────────────────────────────────────


def test_lenient_args_accept_array_and_localized_values(seeded_db):
    """模型照抄「当前条件」的数组形状、写中文规格、带单位数值时也必须能跑通。"""
    model = _scripted_model(
        [
            {
                "tool": chat_agent.SEARCH_TOOL_NAME,
                "args": {
                    "max_price": "3000元",
                    "keywords": [{"label": "机型 MacBook Air M1", "phrases": "macbook air m1"}],
                    "specs": {"add": [{"kind": "内存", "value": "16G"}]},
                },
            },
            {"output": {"status": "ok", "assistant_note": "已按预算和内存筛选。"}},
        ]
    )

    response = _run(model, message="3000 以内 16G 内存的 MacBook Air M1")

    assert response["status"] == "ok"
    assert response["conditions"]["max_price"] == 3000.0
    assert response["conditions"]["specs"] == [{"kind": "memory", "value": 16.0}]
    assert response["conditions"]["keywords"][0]["phrases"] == ["macbook air m1"]
    assert sorted(item["item_id"] for item in response["items"]) == ["1", "2"]


def test_invalid_args_can_be_corrected_on_the_next_attempt(seeded_db):
    """第一次参数完全无法解析时，模型还有预算自我纠正，而不是整轮直接失败。"""
    model = _scripted_model(
        [
            {"tool": chat_agent.SEARCH_TOOL_NAME, "args": {"max_price": "便宜点的"}},
            {"tool": chat_agent.SEARCH_TOOL_NAME, "args": {"max_price": 3000}},
            {"output": {"status": "ok", "assistant_note": "已按 3000 元筛选。"}},
        ]
    )

    response = _run(model)
    assert response["status"] == "ok"
    assert response["conditions"]["max_price"] == 3000.0


def test_persistent_invalid_args_fail_with_short_reason(seeded_db):
    """模型一直给出非法参数时必须报错，但原因要短，且不能超出请求上限。"""
    requests = []

    def fn(messages, info):
        requests.append(1)
        return ModelResponse(
            parts=[ToolCallPart(chat_agent.SEARCH_TOOL_NAME, {"max_price": "便宜点的"})]
        )

    with pytest.raises(InvalidModelOutput) as excinfo:
        _run(FunctionModel(fn))

    message = str(excinfo.value)
    assert excinfo.value.reason == "model_invalid_output"
    assert "docs" not in message and "http" not in message
    assert len(requests) <= chat_agent.CHAT_USAGE_LIMITS.request_limit


def test_retry_budget_is_paired_with_request_limit():
    """只调 retries 不调 request_limit 的话，错误会变成请求超限，用户看到的还是同一句。"""
    assert chat_agent.CHAT_USAGE_LIMITS.request_limit >= chat_agent.AGENT_RETRIES + 2


def test_user_prompt_does_not_expose_condition_arrays():
    """提示词里不能出现 keywords / specs 的数组形状，否则模型会照抄成工具参数。"""
    conditions = normalize_conditions(
        {
            "max_price": 3000,
            "keywords": [{"label": "机型 MacBook Air M1", "phrases": ["macbook air m1"]}],
            "specs": [{"kind": "memory", "value": 16}],
        }
    )

    prompt = chat_agent.build_user_prompt("再便宜点", conditions, TASK_NAMES)

    assert "phrases" not in prompt and '"keywords"' not in prompt
    assert "价格 ≤ 3000 元" in prompt and "内存 16GB" in prompt
