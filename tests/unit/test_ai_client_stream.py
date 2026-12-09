import asyncio
from types import SimpleNamespace

import pytest

from src.infrastructure.external.ai_client import AIClient
from src.services.ai_response_parser import AIResponseTruncatedError


def _client_with(chunks):
    client = AIClient.__new__(AIClient)
    client.settings = SimpleNamespace(
        model_name="fake-model",
        enable_response_format=True,
        enable_thinking=False,
        max_output_tokens=None,
        proxy_url=None,
    )

    async def create(**params):
        async def iterator():
            for chunk in chunks:
                yield chunk

        return iterator()

    client.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    return client


def _chunk(content=None, reasoning=None, finish=None):
    delta = SimpleNamespace(content=content, reasoning_content=reasoning)
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=finish)])


def test_stream_ai_separates_reasoning_from_content():
    client = _client_with([_chunk(reasoning="想一想"), _chunk(content='{"a":'), _chunk(content="1}", finish="stop")])
    parts = asyncio.run(_collect(client.stream_ai([{"role": "user", "content": "hi"}])))
    assert parts == [
        {"content": None, "reasoning": "想一想"},
        {"content": '{"a":', "reasoning": None},
        {"content": "1}", "reasoning": None},
    ]


def test_stream_ai_raises_when_truncated():
    client = _client_with([_chunk(content='{"a":', finish="length")])
    with pytest.raises(AIResponseTruncatedError):
        asyncio.run(_collect(client.stream_ai([{"role": "user", "content": "hi"}])))


async def _collect(agen):
    return [part async for part in agen]
