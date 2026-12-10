import asyncio
import json

import pytest

from src.services import result_chat_service as chat
from src.services.result_chat_service import (
    ClarificationNeeded,
    InvalidModelOutput,
    ResultChatError,
    apply_delta,
    default_conditions,
    handle_chat,
    interpret_message,
    normalize_conditions,
)


TASKS = ["笔记本", "苹果设备"]

BASE = {
    "task_name": "笔记本",
    "min_price": None,
    "max_price": 3000,
    "include_hidden": False,
    "keywords": [{"label": "机型 MacBook Air M1", "phrases": ["macbook air m1"], "exclude": []}],
    "specs": [{"kind": "memory", "value": 16.0}],
}


def test_default_conditions_are_independent_copies():
    first = default_conditions()
    first["keywords"].append({"label": "x", "phrases": ["x"], "exclude": []})
    assert default_conditions()["keywords"] == []


def test_replace_budget_only_changes_price():
    """「预算改为 3500」只替换价格上限，其余条件原样保留。"""
    before = json.loads(json.dumps(BASE))
    after = apply_delta(BASE, {"max_price": 3500}, task_names=TASKS)
    expected = dict(BASE, max_price=3500.0)
    assert after == expected
    assert BASE == before


def test_include_hidden_only_widens_visibility():
    after = apply_delta(BASE, {"include_hidden": True}, task_names=TASKS)
    assert after == dict(BASE, include_hidden=True)
    after = apply_delta(dict(BASE, include_hidden=True), {"include_hidden": False}, task_names=TASKS)
    assert after == BASE


def test_add_replace_and_remove_conditions():
    after = apply_delta(BASE, {"specs": {"add": [{"kind": "storage", "value": 512}]}}, task_names=TASKS)
    assert after["specs"] == [{"kind": "memory", "value": 16.0}, {"kind": "storage", "value": 512.0}]

    # 同名关键词再次出现表示替换
    after = apply_delta(
        BASE,
        {"keywords": {"add": [{"label": "机型 MacBook Air M1", "phrases": ["macbook air m2"]}]}},
        task_names=TASKS,
    )
    assert after["keywords"] == [{"label": "机型 MacBook Air M1", "phrases": ["macbook air m2"], "exclude": []}]

    # 按名称取消关键词、按类别取消规格
    after = apply_delta(
        after,
        {"keywords": {"remove": ["机型 MacBook Air M1"]}, "specs": {"remove": [{"kind": "memory"}]}},
        task_names=TASKS,
    )
    assert after["keywords"] == [] and after["specs"] == []

    # 任务和价格写 null 表示取消
    after = apply_delta(BASE, {"task_name": None, "max_price": None}, task_names=TASKS)
    assert after["task_name"] is None and after["max_price"] is None
    assert after["min_price"] is None and after["specs"] == BASE["specs"]


def test_reset_clears_everything():
    after = apply_delta(BASE, {"reset": True, "max_price": 2000}, task_names=TASKS)
    assert after == dict(default_conditions(), max_price=2000.0)


def test_unknown_task_name_asks_for_clarification():
    with pytest.raises(ClarificationNeeded) as exc:
        apply_delta(BASE, {"task_name": "不存在的任务"}, task_names=TASKS)
    assert "不存在的任务" in exc.value.clarification
    # 任务名大小写不敏感，并回落为库里的原名
    after = apply_delta(BASE, {"task_name": "NOTEBOOK"}, task_names=["Notebook", "其它"])
    assert after["task_name"] == "Notebook"


def test_contradictory_price_range_asks_for_clarification():
    with pytest.raises(ClarificationNeeded):
        apply_delta(BASE, {"min_price": 4000}, task_names=TASKS)


@pytest.mark.parametrize(
    "delta",
    [
        {"max_price": "3000"},
        {"max_price": -1},
        {"include_hidden": "yes"},
        {"keywords": {"add": [{"label": "机型", "phrases": []}]}},
        {"keywords": {"add": [{"label": "机型", "phrases": "macbook"}]}},
        {"specs": {"add": [{"kind": "screen", "value": 13}]}},
        {"specs": {"add": [{"kind": "memory", "value": "16"}]}},
        {"task_name": 123},
        ["not", "a", "dict"],
    ],
)
def test_invalid_delta_is_rejected(delta):
    with pytest.raises((InvalidModelOutput, ValueError)):
        apply_delta(BASE, delta, task_names=TASKS)


@pytest.mark.parametrize(
    "raw",
    [
        {"max_price": -5},
        {"include_hidden": 1},
        {"keywords": [{"label": "x", "phrases": []}]},
        {"specs": [{"kind": "memory", "value": 0}]},
        {"specs": [{"kind": "cpu", "value": 8}]},
        {"min_price": 5000, "max_price": 1000},
        "not-a-dict",
    ],
)
def test_normalize_conditions_rejects_invalid_input(raw):
    with pytest.raises((ValueError, ClarificationNeeded)):
        normalize_conditions(raw)


def test_normalize_conditions_fills_defaults_and_lowercases_phrases():
    conditions = normalize_conditions(
        {"keywords": [{"label": " 机型 ", "phrases": [" MacBook Air M1 ", "macbook air m1"], "exclude": None}]}
    )
    assert conditions["task_name"] is None and conditions["include_hidden"] is False
    assert conditions["keywords"] == [
        {"label": "机型", "phrases": ["macbook air m1"], "exclude": []}
    ]


class FakeAIClient:
    def __init__(self, reply=None, error=None, hang=False):
        self.reply = reply
        self.error = error
        self.hang = hang
        self.requests = []
        self.available = True
        self.closed = False

    def is_available(self):
        return self.available

    def refresh(self):
        self.available = False

    async def _call_ai(self, messages, **kwargs):
        self.requests.append((messages, kwargs))
        if self.hang:
            await asyncio.sleep(10)
        if self.error:
            raise self.error
        return self.reply

    async def close(self):
        self.closed = True


def test_interpret_message_parses_json_with_fenced_output():
    client = FakeAIClient(reply='```json\n{"max_price": 3000}\n```')
    delta = asyncio.run(interpret_message("3000 以内", default_conditions(), TASKS, ai_client=client))
    assert delta == {"max_price": 3000}
    messages, kwargs = client.requests[0]
    assert messages[0]["role"] == "system" and "可选任务名" in messages[1]["content"]
    assert "笔记本" in messages[1]["content"]
    assert kwargs["enable_json_output"] is True


def test_interpret_message_rejects_unusable_output():
    for reply in ("不是 JSON", "[1, 2, 3]", '{"a": '):
        with pytest.raises(InvalidModelOutput):
            asyncio.run(interpret_message("找电脑", default_conditions(), TASKS, ai_client=FakeAIClient(reply=reply)))


def test_interpret_message_reports_timeout(monkeypatch):
    monkeypatch.setenv("CHAT_MODEL_TIMEOUT_SECONDS", "0.2")
    client = FakeAIClient(hang=True)
    with pytest.raises(ResultChatError) as exc:
        asyncio.run(interpret_message("找电脑", default_conditions(), TASKS, ai_client=client))
    assert exc.value.reason == "model_timeout" and exc.value.status_code == 504


def test_interpret_message_reports_unavailable_model():
    client = FakeAIClient()
    client.available = False
    with pytest.raises(ResultChatError) as exc:
        asyncio.run(interpret_message("找电脑", default_conditions(), TASKS, ai_client=client))
    assert exc.value.reason == "model_unavailable"


def test_interpret_message_reports_model_failure():
    client = FakeAIClient(error=RuntimeError("boom"))
    with pytest.raises(ResultChatError) as exc:
        asyncio.run(interpret_message("找电脑", default_conditions(), TASKS, ai_client=client))
    assert exc.value.reason == "model_error" and exc.value.status_code == 502


@pytest.fixture()
def fake_model(monkeypatch):
    """用固定的模型响应替换真实模型调用。"""
    queue: list = []

    async def fake_interpret(message, conditions, task_names, *, ai_client=None):
        queue.append((message, json.loads(json.dumps(conditions)), list(task_names)))
        return queue_delta.pop(0)

    queue_delta: list = []
    monkeypatch.setattr(chat, "interpret_message", fake_interpret)
    return queue, queue_delta


@pytest.fixture()
def search_stub(monkeypatch):
    calls = []

    async def fake_search(conditions, **kwargs):
        calls.append((json.loads(json.dumps(conditions)), kwargs))
        return {"total_items": 7, "items": [{"item_id": "1"}], "page": kwargs.get("page", 1), "limit": kwargs.get("limit", 20)}

    monkeypatch.setattr(chat, "search_history_items", fake_search)
    monkeypatch.setattr(chat, "list_history_task_names", _no_tasks)
    return calls


async def _no_tasks():
    return TASKS


def test_handle_chat_returns_full_conditions_and_page(fake_model, search_stub):
    queue, deltas = fake_model
    deltas.append({"max_price": 3000})
    result = asyncio.run(handle_chat(message="3000 以内", conditions=None, page=2, limit=5))
    assert queue[0][0] == "3000 以内" and queue[0][1] == default_conditions()
    assert result["status"] == "ok" and result["clarification"] is None
    assert result["conditions"]["max_price"] == 3000.0
    assert result["condition_labels"] == ["价格 ≤ 3000 元"]
    assert result["total_items"] == 7 and result["page"] == 2 and result["limit"] == 5
    assert search_stub[0][1]["page"] == 2


def test_handle_chat_clarification_keeps_previous_conditions(fake_model, search_stub):
    queue, deltas = fake_model
    deltas.append({"clarification": "你想找哪一类商品？"})
    previous = normalize_conditions(BASE)
    result = asyncio.run(handle_chat(message="随便看看", conditions=BASE))
    assert result["status"] == "needs_clarification"
    assert result["clarification"] == "你想找哪一类商品？"
    assert result["conditions"] == previous and result["total_items"] is None and result["items"] == []
    # 没有执行检索
    assert search_stub == []


def test_handle_chat_unknown_task_keeps_previous_conditions(fake_model, search_stub):
    queue, deltas = fake_model
    deltas.append({"task_name": "不存在的任务"})
    result = asyncio.run(handle_chat(message="只看手机任务", conditions=BASE))
    assert result["status"] == "needs_clarification"
    assert result["conditions"] == normalize_conditions(BASE)


def test_handle_chat_invalid_delta_raises_without_searching(fake_model, search_stub):
    queue, deltas = fake_model
    deltas.append({"max_price": "很贵"})
    with pytest.raises(InvalidModelOutput):
        asyncio.run(handle_chat(message="很贵的", conditions=BASE))
    assert search_stub == []


def test_handle_chat_blank_message_only_requeries(search_stub):
    result = asyncio.run(handle_chat(message="   ", conditions=BASE, sort_by="crawl_time", sort_order="desc"))
    assert result["status"] == "ok" and result["conditions"] == normalize_conditions(BASE)
    assert search_stub[0][1]["sort_by"] == "crawl_time"


# ── Agent 编排失败回退 ──────────────────────────────────────────────────


def _boom_agent(monkeypatch):
    from src.services.chat_agent import agent as chat_agent

    async def boom(**kwargs):
        raise InvalidModelOutput("Tool 'search_history_tool' exceeded max retries count of 3")

    monkeypatch.setattr(chat_agent, "run_agent_chat", boom)


def test_agent_failure_falls_back_to_direct_model(monkeypatch, search_stub):
    """Agent 编排失败时退回直连链路，而不是把 502 直接甩给用户。"""
    _boom_agent(monkeypatch)
    monkeypatch.setattr(chat, "AIClient", lambda: FakeAIClient(reply='{"max_price": 3000}'))

    result = asyncio.run(handle_chat(message="3000 以内", conditions=None))

    assert result["status"] == "ok"
    assert result["conditions"]["max_price"] == 3000.0


def test_agent_failure_respects_fallback_switch(monkeypatch, search_stub):
    monkeypatch.setenv("CHAT_AGENT_FALLBACK", "false")
    _boom_agent(monkeypatch)
    monkeypatch.setattr(chat, "AIClient", lambda: FakeAIClient(reply='{"max_price": 3000}'))

    with pytest.raises(InvalidModelOutput):
        asyncio.run(handle_chat(message="3000 以内", conditions=None))
