import asyncio
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.routes import result_chat
from src.infrastructure.persistence.sqlite_bootstrap import bootstrap_sqlite_storage
from src.services import result_chat_service
from src.services.history_search_service import HistorySearchError
from src.services.result_chat_service import InvalidModelOutput, ResultChatError
from src.services.result_storage_service import save_result_record, update_item_status


DEFAULT_CONDITIONS = {
    "task_name": None,
    "min_price": None,
    "max_price": None,
    "include_hidden": False,
    "keywords": [],
    "specs": [],
}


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


# 联调验收用的测试数据。
ITEM_A, ITEM_B, ITEM_C, ITEM_D, ITEM_E = range(1, 6)
SEED = [
    _record(ITEM_A, "笔记本", "¥3000", "MacBook Air M1 16GB 内存"),
    _record(ITEM_B, "苹果设备", "¥2800", "MacBook Air M1 16GB 内存"),
    _record(ITEM_C, "笔记本", "¥2600", "MacBook Air M1 256GB 硬盘"),
    _record(ITEM_D, "笔记本", "¥2700", "MacBook Air M1 16GB 内存"),
    _record(ITEM_E, "笔记本", "¥3300", "MacBook Air M1 16GB 内存"),
]


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    bootstrap_sqlite_storage()
    for record in SEED:
        asyncio.run(save_result_record(record, record["搜索关键字"]))
    asyncio.run(update_item_status("笔记本_full_data.jsonl", str(ITEM_D), "hidden"))

    replies: list = []

    async def fake_interpret(message, conditions, task_names, *, ai_client=None):
        replies.append((message, conditions, list(task_names)))
        return deltas.pop(0)

    deltas: list = []
    monkeypatch.setattr(result_chat_service, "interpret_message", fake_interpret)

    app = FastAPI()
    app.include_router(result_chat.router)
    return TestClient(app), replies, deltas


def _post(test_client, message, conditions=None, **extra):
    payload = {"message": message, "conditions": conditions or DEFAULT_CONDITIONS, **extra}
    response = test_client.post("/api/results/chat", json=payload)
    assert response.status_code == 200, response.text
    return response.json()


def _ids(payload):
    return sorted(item["item_id"] for item in payload["items"])


def test_conversation_keeps_and_adjusts_conditions(client):
    api, replies, deltas = client

    # 1. 找 3000 元以内的 MacBook Air M1 → A、B、C
    deltas.append(
        {"max_price": 3000, "keywords": {"add": [{"label": "机型 MacBook Air M1", "phrases": ["macbook air m1"]}]}}
    )
    payload = _post(api, "找 3000 元以内的 MacBook Air M1")
    assert payload["status"] == "ok"
    assert _ids(payload) == [str(ITEM_A), str(ITEM_B), str(ITEM_C)]
    assert payload["condition_labels"] == ["价格 ≤ 3000 元", "机型 MacBook Air M1"]
    assert payload["total_items"] == 3
    assert replies[0][2] == ["笔记本", "苹果设备"]

    # 2. 只看 16GB 内存 → A、B（C 只写了硬盘，不能确认内存）
    conditions = payload["conditions"]
    deltas.append({"specs": {"add": [{"kind": "memory", "value": 16}]}})
    payload = _post(api, "只看 16GB 内存", conditions)
    assert _ids(payload) == [str(ITEM_A), str(ITEM_B)]
    assert payload["conditions"]["max_price"] == 3000.0
    assert payload["conditions"]["keywords"] == conditions["keywords"]

    # 3. 只看「笔记本」任务 → A
    deltas.append({"task_name": "笔记本"})
    payload = _post(api, "只看「笔记本」任务", payload["conditions"])
    assert _ids(payload) == [str(ITEM_A)]
    assert payload["conditions"]["task_name"] == "笔记本"

    # 4. 也看看隐藏的 → A、D
    deltas.append({"include_hidden": True})
    payload = _post(api, "也看看隐藏的", payload["conditions"])
    assert _ids(payload) == [str(ITEM_A), str(ITEM_D)]
    hidden = next(item for item in payload["items"] if item["item_id"] == str(ITEM_D))
    assert hidden["is_hidden"] is True and hidden["hidden_reason"] == "manual"
    assert payload["condition_labels"][-1] == "包含隐藏商品"

    # 5. 预算改为 3500 元 → A、D、E（机型、内存、任务、隐藏范围都保留）
    deltas.append({"max_price": 3500})
    payload = _post(api, "预算改为 3500 元", payload["conditions"])
    assert _ids(payload) == [str(ITEM_A), str(ITEM_D), str(ITEM_E)]
    assert payload["conditions"]["max_price"] == 3500.0
    assert payload["conditions"]["task_name"] == "笔记本"
    assert payload["conditions"]["include_hidden"] is True
    assert payload["conditions"]["specs"] == [{"kind": "memory", "value": 16.0}]

    # 6. 预算改为 2000 元 → 0 条，条件仍然完整返回，可继续追问
    deltas.append({"max_price": 2000})
    payload = _post(api, "预算改为 2000 元", payload["conditions"])
    assert payload["status"] == "ok" and payload["total_items"] == 0 and payload["items"] == []
    assert "价格 ≤ 2000 元" in payload["condition_labels"]

    deltas.append({"max_price": 3000})
    payload = _post(api, "那就 3000 吧", payload["conditions"])
    assert _ids(payload) == [str(ITEM_A), str(ITEM_D)]


def test_items_are_traceable_to_saved_records(client):
    api, _, deltas = client
    deltas.append({"max_price": 3000, "specs": {"add": [{"kind": "memory", "value": 16}]}})
    payload = _post(api, "3000 以内 16G 内存的")
    item = next(entry for entry in payload["items"] if entry["item_id"] == str(ITEM_A))
    assert item["title"] == "MacBook Air M1 16GB 内存"
    assert item["price"] == 3000 and item["price_display"] == "¥3000"
    assert item["link"] == "https://www.goofish.com/item?id=1"
    assert item["task_name"] == "笔记本"
    evidence = {(entry["condition"], entry["field"], entry["text"]) for entry in item["evidence"]}
    memory_evidence = next(entry for entry in item["evidence"] if entry["condition"] == "内存 16GB")
    assert memory_evidence["field"] == "商品标题" and "16GB 内存" in memory_evidence["text"]
    assert ("价格 ≤ 3000 元", "当前售价", "¥3000") in evidence


def test_new_conversation_starts_from_default_scope(client):
    api, replies, deltas = client
    deltas.append({"max_price": 3000})
    _post(api, "3000 以内")
    previous = {"task_name": "笔记本", "max_price": 3000, "include_hidden": True}

    deltas.append({"include_hidden": True})
    _post(api, "也看看隐藏的", previous)
    assert replies[-1][1]["include_hidden"] is True

    # 新对话：前端不带上一轮条件，任务 / 预算 / 隐藏范围全部回到默认
    deltas.append({"max_price": 3500})
    payload = _post(api, "找 3500 以内的")
    assert replies[-1][1] == DEFAULT_CONDITIONS
    assert payload["conditions"] == dict(DEFAULT_CONDITIONS, max_price=3500.0)


def test_model_failure_keeps_previous_conditions_and_can_retry(client):
    api, replies, deltas = client
    previous = dict(DEFAULT_CONDITIONS, max_price=3000)

    for error, status, reason in [
        (ResultChatError("模型响应超时，请重试。", "model_timeout", 504), 504, "model_timeout"),
        (InvalidModelOutput(), 502, "model_invalid_output"),
        (ResultChatError("AI 模型未配置", "model_unavailable"), 503, "model_unavailable"),
    ]:
        async def fail(*args, _error=error, **kwargs):
            raise _error

        deltas.clear()
        api.app.dependency_overrides.clear()
        original = result_chat_service.interpret_message
        result_chat_service.interpret_message = fail
        try:
            response = api.post("/api/results/chat", json={"message": "找电脑", "conditions": previous})
        finally:
            result_chat_service.interpret_message = original
        assert response.status_code == status
        assert response.json()["detail"]["reason"] == reason
        assert "重试" in response.json()["detail"]["message"] or reason == "model_unavailable"

    # 重试成功后沿用之前提交的条件
    deltas.append({"max_price": 3500})
    payload = _post(api, "预算改为 3500", previous)
    assert payload["conditions"] == dict(DEFAULT_CONDITIONS, max_price=3500.0)


def test_clarification_returns_previous_conditions(client):
    api, _, deltas = client
    deltas.append({"clarification": "你想找哪一类商品？"})
    payload = _post(api, "随便看看")
    assert payload["status"] == "needs_clarification"
    assert payload["clarification"] == "你想找哪一类商品？"
    assert payload["conditions"] == DEFAULT_CONDITIONS and payload["total_items"] is None

    deltas.append({"task_name": "不存在的任务"})
    payload = _post(api, "只看手机任务", dict(DEFAULT_CONDITIONS, max_price=3000))
    assert payload["status"] == "needs_clarification"
    assert "不存在的任务" in payload["clarification"]
    assert payload["conditions"]["max_price"] == 3000


def test_storage_failure_is_reported(client, monkeypatch):
    api, _, deltas = client
    deltas.append({"max_price": 3000})

    async def broken_search(*args, **kwargs):
        raise HistorySearchError("读取历史商品库失败: disk I/O error")

    monkeypatch.setattr(result_chat_service, "search_history_items", broken_search)
    response = api.post("/api/results/chat", json={"message": "3000 以内"})
    assert response.status_code == 503
    assert response.json()["detail"]["reason"] == "storage_error"


def test_blank_message_requeries_without_model(client):
    api, replies, deltas = client
    payload = _post(api, "   ", dict(DEFAULT_CONDITIONS, max_price=3000), page=1, limit=2)
    assert payload["total_items"] == 3 and len(payload["items"]) == 2
    page2 = _post(api, "", dict(DEFAULT_CONDITIONS, max_price=3000), page=2, limit=2)
    assert len(page2["items"]) == 1 and page2["page"] == 2
    assert replies == [] and deltas == []


def test_invalid_request_is_rejected(client):
    api, _, _ = client
    assert api.post("/api/results/chat", json={"conditions": {"max_price": -1}}).status_code == 422
    assert api.post("/api/results/chat", json={"conditions": {"specs": [{"kind": "cpu", "value": 8}]}}).status_code == 422
    assert api.post("/api/results/chat", json={"message": "x" * 1001}).status_code == 422
    assert api.post("/api/results/chat", json={"limit": 101}).status_code == 422


def _parse_sse(text):
    events = []
    for block in text.split("\n\n"):
        name, data = None, []
        for line in block.splitlines():
            if line.startswith("event:"):
                name = line[len("event:"):].strip()
            elif line.startswith("data:"):
                data.append(line[len("data:"):].strip())
        if name:
            events.append((name, json.loads("".join(data))))
    return events


def _fake_interpreter(deltas):
    """用固定的流式模型响应替换真实模型。"""
    queue = list(deltas)

    async def fake(message, conditions, task_names, *, ai_client=None):
        yield {"event": "thinking", "data": {"text": "先看预算，"}}
        yield {"event": "thinking", "data": {"text": "再看机型。"}}
        yield {"event": "delta", "data": {"delta": queue.pop(0)}}

    return fake


def test_stream_endpoint_emits_events(client, monkeypatch):
    api, _, _ = client
    monkeypatch.setattr(
        result_chat_service,
        "stream_interpret_message",
        _fake_interpreter([{"max_price": 3000, "keywords": {"add": [{"label": "机型 MacBook Air M1", "phrases": ["macbook air m1"]}]}}]),
    )
    response = api.post("/api/results/chat/stream", json={"message": "3000 以内的 MacBook Air M1"})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    events = _parse_sse(response.text)
    assert [name for name, _ in events] == ["stage", "thinking", "thinking", "stage", "result"]
    result = events[-1][1]
    assert result["status"] == "ok" and sorted(item["item_id"] for item in result["items"]) == ["1", "2", "3"]
    assert result["condition_labels"] == ["价格 ≤ 3000 元", "机型 MacBook Air M1"]


def test_stream_endpoint_clarification_and_requery(client, monkeypatch):
    api, _, _ = client
    monkeypatch.setattr(result_chat_service, "stream_interpret_message", _fake_interpreter([{"clarification": "想找哪类商品？"}]))
    events = _parse_sse(api.post("/api/results/chat/stream", json={"message": "随便看看"}).text)
    assert events[-1][0] == "result" and events[-1][1]["status"] == "needs_clarification"

    # 空消息只检索，不经过模型
    events = _parse_sse(
        api.post("/api/results/chat/stream", json={"message": "", "conditions": dict(DEFAULT_CONDITIONS, max_price=2800)}).text
    )
    assert [name for name, _ in events] == ["stage", "result"]
    assert events[-1][1]["total_items"] == 2


def test_stream_endpoint_reports_errors_as_events(client, monkeypatch):
    api, _, _ = client

    async def broken(message, conditions, task_names, *, ai_client=None):
        raise ResultChatError("模型响应超时，请重试。", "model_timeout", 504)
        yield  # pragma: no cover - 使其成为异步生成器

    monkeypatch.setattr(result_chat_service, "stream_interpret_message", broken)
    events = _parse_sse(api.post("/api/results/chat/stream", json={"message": "找电脑"}).text)
    assert events[-1][0] == "error" and events[-1][1]["reason"] == "model_timeout"
    assert "重试" in events[-1][1]["message"]

    async def broken_search(*args, **kwargs):
        raise HistorySearchError("读取历史商品库失败: disk I/O error")

    monkeypatch.setattr(result_chat_service, "search_history_items", broken_search)
    events = _parse_sse(api.post("/api/results/chat/stream", json={"message": ""}).text)
    assert events[-1][0] == "error" and events[-1][1]["reason"] == "storage_error"


def test_stream_endpoint_rejects_invalid_request(client):
    api, _, _ = client
    assert api.post("/api/results/chat/stream", json={"conditions": {"max_price": -1}}).status_code == 422
