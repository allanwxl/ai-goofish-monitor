"""
对话找商品使用的模型工厂。

复用 ``AISettings`` 和 ``AIClient`` 里已经验证过的 OpenAI 兼容配置，包括
``_sanitize_no_proxy_env()`` 对 IPv6 NO_PROXY 的修复——不修的话 httpx 在构造
代理 mounts 时会把 ``[::1]`` 当成端口去解析并报错。
"""
from __future__ import annotations

import os
from typing import Tuple

from openai import AsyncOpenAI

from src.infrastructure.config.settings import AISettings
from src.infrastructure.external.ai_client import _sanitize_no_proxy_env


def build_chat_model(settings: AISettings) -> Tuple["object", AsyncOpenAI]:
    """构造 PydanticAI 模型与底层客户端，返回 ``(model, client)``。

    调用方负责在 ``finally`` 里 ``await client.close()``。
    """
    # 延迟导入：没装 pydantic-ai 时 result_chat_service 要能正常回退到旧链路。
    from pydantic_ai.models.openai import OpenAIChatModel
    from pydantic_ai.providers.openai import OpenAIProvider

    if settings.proxy_url:
        os.environ["HTTP_PROXY"] = settings.proxy_url
        os.environ["HTTPS_PROXY"] = settings.proxy_url

    _sanitize_no_proxy_env()

    client = AsyncOpenAI(api_key=settings.api_key, base_url=settings.base_url or None)
    provider = OpenAIProvider(openai_client=client)
    model = OpenAIChatModel(settings.model_name, provider=provider)
    return model, client
