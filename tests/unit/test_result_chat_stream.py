import asyncio
import json

import pytest

from src.services import result_chat_service as chat
from src.services.history_search_service import HistorySearchError
from src.services.result_chat_service import (
    InvalidModelOutput,
    ResultChatError,
    stream_chat,
    stream_interpret_message,
)
from src.services.ai_response_parser import AIResponseTruncatedError


DEFAULT = chat.default_conditions()
TASKS = ["笔记本", "苹果设备"]


class FakeStreamClient:
    """按脚本逐段产出内容的假模型客户端。"""

    def __init__(self, script, error=None, available=True):
        # script: [(reasoning, content), ...]
        self.script = list(script)
        self.error = error
        self.available = available
        self.budgets = []
        self.closed = False

    def is_available(self):
        return self.available

    def refresh(self):
        self.available = False

    async def stream_ai(self, messages, *, temperature, max_output_tokens, enable_json_output):
        self.budgets.append(max_output_tokens)
        if self.error:
            raise self.error
        for reasoning, content in self.script:
            if reasoning:
                yield {"content": None, "reasoning": reasoning}
            if content:
                yield {"content": content, "reasoning": None}

    async def close(self):
        self.closed = True


async def _collect(agen):
    return [event async for event in agen]


def test_stream_interpret_emits_thinking_then_delta():
    client = FakeStreamClient([("先看预算", None), (None, '{"max_p'), ("再定机型", None), (None, 'rice": 3000}')])
    events = asyncio.run(_collect(stream_interpret_message("3000 以内", DEFAULT, TASKS, ai_client=client)))
    assert [event["event"] for event in events] == ["thinking", "thinking", "delta"]
    assert "".join(event["data"]["text"] for event in events[:2]) == "先看预算再定机型"
    assert events[-1]["data"]["delta"] == {"max_price": 3000}


def test_stream_interpret_retries_once_with_larger_budget():
    class TruncateOnce(FakeStreamClient):
        async def stream_ai(self, messages, **kwargs):
            self.budgets.append(kwargs["max_output_tokens"])
            if len(self.budgets) == 1:
                yield {"content": '{"max_price": 30', "reasoning": None}
                raise AIResponseTruncatedError("truncated")
            yield {"content": '{"max_price": 3000}', "reasoning": None}

    client = TruncateOnce([])
    events = asyncio.run(_collect(stream_interpret_message("3000 以内", DEFAULT, TASKS, ai_client=client)))
    assert [event["event"] for event in events] == ["stage", "delta"]
    assert events[0]["data"] == {"stage": "retrying"}
    assert events[-1]["data"]["delta"] == {"max_price": 3000}
    assert client.budgets[1] == client.budgets[0] * 2


@pytest.mark.parametrize(
    "script, error, reason",
    [
        ([], None, "model_invalid_output"),  # 空内容
        ([(None, "不是 JSON")], None, "model_invalid_output"),
        ([(None, "[1, 2]")], None, "model_invalid_output"),
        ([], RuntimeError("boom"), "model_error"),
        ([], AIResponseTruncatedError("truncated"), "model_invalid_output"),
    ],
)
def test_stream_interpret_reports_failures(script, error, reason):
    client = FakeStreamClient(script, error=error)
    with pytest.raises(ResultChatError) as exc:
        asyncio.run(_collect(stream_interpret_message("找电脑", DEFAULT, TASKS, ai_client=client)))
    assert exc.value.reason == reason


def test_stream_interpret_reports_idle_timeout(monkeypatch):
    monkeypatch.setenv("CHAT_MODEL_TIMEOUT_SECONDS", "0.2")

    class Stalled(FakeStreamClient):
        async def stream_ai(self, messages, **kwargs):
            yield {"content": None, "reasoning": "想一想"}
            await asyncio.sleep(5)

    with pytest.raises(ResultChatError) as exc:
        asyncio.run(_collect(stream_interpret_message("找电脑", DEFAULT, TASKS, ai_client=Stalled([]))))
    assert exc.value.reason == "model_timeout"


def test_stream_interpret_reports_unavailable_model():
    client = FakeStreamClient([], available=False)
    with pytest.raises(ResultChatError) as exc:
        asyncio.run(_collect(stream_interpret_message("找电脑", DEFAULT, TASKS, ai_client=client)))
    assert exc.value.reason == "model_unavailable"


@pytest.fixture()
def fake_search(monkeypatch):
    async def fake(conditions, **kwargs):
        return {
            "total_items": 2,
            "items": [{"item_id": "A", "evidence": []}, {"item_id": "B", "evidence": []}],
            "page": kwargs.get("page", 1),
            "limit": kwargs.get("limit", 20),
        }

    async def tasks():
        return TASKS

    monkeypatch.setattr(chat, "search_history_items", fake)
    monkeypatch.setattr(chat, "list_history_task_names", tasks)


def test_stream_chat_event_order(fake_search):
    client = FakeStreamClient([("想一想", None), (None, '{"task_name": "笔记本", "max_price": 3000}')])
    events = asyncio.run(
        _collect(stream_chat(message="笔记本 3000 以内", conditions=None, ai_client=client))
    )
    assert [event["event"] for event in events] == ["stage", "thinking", "stage", "result"]
    assert [event["data"]["stage"] for event in events if event["event"] == "stage"] == ["interpreting", "searching"]
    result = events[-1]["data"]
    assert result["status"] == "ok" and result["total_items"] == 2
    assert result["condition_labels"] == ["任务：笔记本", "价格 ≤ 3000 元"]
    assert [item["item_id"] for item in result["items"]] == ["A", "B"]


def test_stream_chat_without_message_skips_model(fake_search):
    events = asyncio.run(_collect(stream_chat(message="  ", conditions=dict(DEFAULT, max_price=3000), page=2)))
    assert [event["event"] for event in events] == ["stage", "result"]
    assert events[-1]["data"]["page"] == 2 and events[-1]["data"]["conditions"]["max_price"] == 3000.0


def test_stream_chat_clarification_keeps_conditions(fake_search):
    previous = dict(DEFAULT, max_price=3000)
    client = FakeStreamClient([(None, '{"clarification": "想找哪类商品？"}')])
    events = asyncio.run(_collect(stream_chat(message="随便看看", conditions=previous, ai_client=client)))
    result = events[-1]["data"]
    assert events[-1]["event"] == "result" and result["status"] == "needs_clarification"
    assert result["conditions"] == chat.normalize_conditions(previous) and result["items"] == []


def test_stream_chat_unknown_task_asks_for_clarification(fake_search):
    client = FakeStreamClient([(None, '{"task_name": "不存在的任务"}')])
    events = asyncio.run(_collect(stream_chat(message="看手机任务", conditions=None, ai_client=client)))
    assert events[-1]["data"]["status"] == "needs_clarification"
    assert "不存在的任务" in events[-1]["data"]["clarification"]


def test_stream_chat_invalid_delta_raises(fake_search):
    client = FakeStreamClient([(None, '{"max_price": "很贵"}')])
    with pytest.raises(InvalidModelOutput):
        asyncio.run(_collect(stream_chat(message="很贵的", conditions=None, ai_client=client)))


def test_stream_chat_storage_error_propagates(monkeypatch):
    async def broken(*args, **kwargs):
        raise HistorySearchError("读取历史商品库失败")

    monkeypatch.setattr(chat, "search_history_items", broken)
    with pytest.raises(HistorySearchError):
        asyncio.run(_collect(stream_chat(message="", conditions=None)))
