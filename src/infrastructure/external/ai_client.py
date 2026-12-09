"""
AI 客户端封装
提供统一的 AI 调用接口
"""
import ipaddress
import os
import json
import base64
from typing import Dict, List, Optional
from datetime import datetime
from dotenv import load_dotenv
from openai import AsyncOpenAI
from src.ai_message_builder import (
    build_analysis_text_prompt,
    build_user_message_content,
)
from src.infrastructure.config.settings import AISettings
from src.infrastructure.config.env_manager import env_manager
from src.services.ai_request_compat import (
    CHAT_COMPLETIONS_API_MODE,
    RESPONSES_API_MODE,
    build_ai_request_params,
    create_ai_response_async,
    detect_response_truncation,
    is_chat_completions_api_unsupported_error,
    is_json_output_unsupported_error,
    is_responses_api_unsupported_error,
    is_temperature_unsupported_error,
    remove_temperature_param,
)
from src.services.ai_response_parser import (
    AIResponseTruncatedError,
    EmptyAIResponseError,
    extract_ai_response_content,
    parse_ai_response_json,
)


# 推理模型的推理 token 与最终答案共享同一个 max_tokens 预算，预算过小会导致
# content 被挤空（finish_reason=length）。默认给足预算。
DEFAULT_MAX_OUTPUT_TOKENS = 32768


def _normalize_no_proxy_host(part: str) -> str:
    """Return an httpx-safe NO_PROXY host, or the original entry if unchanged."""
    candidate = part.strip()
    if candidate.startswith("[") and "]" in candidate:
        inner, _, suffix = candidate[1:].partition("]")
        unwrapped = f"{inner}{suffix}"
        host = unwrapped.split("/", 1)[0]
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            return part
        candidate = unwrapped

    if "/" not in candidate:
        return candidate

    host, _, _prefix = candidate.partition("/")
    try:
        ipaddress.IPv6Address(host)
    except ValueError:
        return candidate
    return host


def _sanitize_no_proxy_env() -> None:
    """Normalize IPv6 entries in NO_PROXY / no_proxy for httpx <= 0.28.1.

    Two forms are rejected while building proxy mounts:

    - ``::1/128`` is wrapped as ``[::1/128]``, and the prefix is parsed as a port.
    - ``[::1]`` is not recognized as IPv6, so it becomes ``all://*[::1]`` and
      fails with ``Invalid port: ':1]'``.

    httpx only does exact-host comparison, so stripping the prefix length and
    unwrapping bracketed IPv6 literals is safe. IPv4 CIDR entries are kept.

    See https://github.com/encode/httpx/pull/3741
    """
    for key in ("NO_PROXY", "no_proxy"):
        value = os.environ.get(key)
        if not value:
            continue
        parts = [h.strip() for h in value.split(",")]
        cleaned = [_normalize_no_proxy_host(part) for part in parts]
        if cleaned != parts:
            os.environ[key] = ",".join(cleaned)


class AIClient:
    """AI 客户端封装"""

    def __init__(self):
        self.settings: Optional[AISettings] = None
        self.client: Optional[AsyncOpenAI] = None
        self.refresh()

    def _load_settings(self) -> None:
        load_dotenv(dotenv_path=env_manager.env_file, override=True)
        self.settings = AISettings()

    def refresh(self) -> None:
        self._load_settings()
        self.client = self._initialize_client()

    def _initialize_client(self) -> Optional[AsyncOpenAI]:
        """初始化 OpenAI 客户端"""
        if not self.settings or not self.settings.is_configured():
            print("警告：AI 配置不完整，AI 功能将不可用")
            return None

        try:
            if self.settings.proxy_url:
                print(f"正在为 AI 请求使用代理: {self.settings.proxy_url}")
                os.environ['HTTP_PROXY'] = self.settings.proxy_url
                os.environ['HTTPS_PROXY'] = self.settings.proxy_url

            _sanitize_no_proxy_env()

            return AsyncOpenAI(
                api_key=self.settings.api_key,
                base_url=self.settings.base_url
            )
        except Exception as e:
            print(f"初始化 AI 客户端失败: {e}")
            return None

    def is_available(self) -> bool:
        """检查 AI 客户端是否可用"""
        return self.client is not None

    async def close(self) -> None:
        """关闭底层异步客户端，避免事件循环结束后再触发清理。"""
        client = self.client
        self.client = None
        if client is None:
            return

        close = getattr(client, "close", None)
        if close is None:
            return
        await close()

    @staticmethod
    def encode_image(image_path: str) -> Optional[str]:
        """将图片编码为 Base64"""
        if not image_path or not os.path.exists(image_path):
            return None
        try:
            with open(image_path, "rb") as f:
                return base64.b64encode(f.read()).decode('utf-8')
        except Exception as e:
            print(f"编码图片失败: {e}")
            return None

    async def analyze(
        self,
        product_data: Dict,
        image_paths: List[str],
        prompt_text: str
    ) -> Optional[Dict]:
        """
        分析商品数据

        Args:
            product_data: 商品数据
            image_paths: 图片路径列表
            prompt_text: 分析提示词

        Returns:
            分析结果
        """
        if not self.is_available():
            print("AI 客户端不可用")
            return None

        try:
            messages = self._build_messages(product_data, image_paths, prompt_text)
            response = await self._call_ai(messages)
            return self._parse_response(response)
        except Exception as e:
            print(f"AI 分析失败: {e}")
            return None

    def _build_messages(self, product_data: Dict, image_paths: List[str], prompt_text: str) -> List[Dict]:
        """构建 AI 消息"""
        product_json = json.dumps(product_data, ensure_ascii=False, indent=2)
        image_data_urls: List[str] = []
        for path in image_paths:
            base64_img = self.encode_image(path)
            if base64_img:
                image_data_urls.append(f"data:image/jpeg;base64,{base64_img}")

        text_prompt = build_analysis_text_prompt(
            product_json,
            prompt_text,
            include_images=bool(image_data_urls),
        )
        user_content = build_user_message_content(text_prompt, image_data_urls)
        return [{"role": "user", "content": user_content}]

    async def _call_ai(
        self,
        messages: List[Dict],
        *,
        temperature: float = 0.1,
        max_output_tokens: Optional[int] = None,
        enable_json_output: Optional[bool] = None,
    ) -> str:
        """调用 AI API"""
        api_mode = CHAT_COMPLETIONS_API_MODE
        use_response_format = (
            self.settings.enable_response_format
            if enable_json_output is None
            else enable_json_output
        )
        use_temperature = True
        max_attempts = 4
        # 显式传值优先；否则取配置中的输出预算（推理模型需要较大预算）。
        if max_output_tokens is None:
            max_output_tokens = (
                getattr(self.settings, "max_output_tokens", None)
                or DEFAULT_MAX_OUTPUT_TOKENS
            )

        for attempt in range(max_attempts):
            request_params = build_ai_request_params(
                api_mode,
                model=self.settings.model_name,
                messages=messages,
                temperature=temperature,
                max_output_tokens=max_output_tokens,
                enable_json_output=use_response_format,
            )
            if not use_temperature:
                request_params = remove_temperature_param(request_params)

            if self.settings.enable_thinking:
                request_params["extra_body"] = {"enable_thinking": False}

            try:
                response = await create_ai_response_async(
                    self.client,
                    api_mode,
                    request_params,
                )

                # 截断时 content 会被挤空，必须在提取内容之前判断，否则会回退到
                # reasoning_content，把"输出被截断"伪装成"JSON 解析失败"。
                truncated, truncation_reason = detect_response_truncation(response)
                if truncated:
                    raise AIResponseTruncatedError(
                        f"AI输出被max_tokens上限截断（{truncation_reason}），"
                        f"当前预算={max_output_tokens}"
                    )

                return extract_ai_response_content(response)
            except AIResponseTruncatedError as exc:
                if attempt < max_attempts - 1:
                    print(
                        f"AI输出被截断，正在提高预算后重试 "
                        f"({attempt + 2}/{max_attempts}): {exc}"
                    )
                    max_output_tokens = min(
                        max_output_tokens * 2,
                        DEFAULT_MAX_OUTPUT_TOKENS * 4,
                    )
                    continue
                raise exc
            except EmptyAIResponseError as exc:
                if attempt < max_attempts - 1:
                    print(
                        f"AI响应为空，正在自动重试 ({attempt + 2}/{max_attempts})"
                    )
                    continue
                raise exc
            except Exception as exc:
                changed = False
                if (
                    api_mode == CHAT_COMPLETIONS_API_MODE
                    and is_chat_completions_api_unsupported_error(exc)
                ):
                    api_mode = RESPONSES_API_MODE
                    changed = True
                    print("当前服务未实现 Chat Completions API，正在自动回退到 Responses API")
                elif (
                    api_mode == RESPONSES_API_MODE
                    and is_responses_api_unsupported_error(exc)
                ):
                    api_mode = CHAT_COMPLETIONS_API_MODE
                    changed = True
                    print("当前服务未实现 Responses API，正在自动回退到 Chat Completions API")
                if use_response_format and is_json_output_unsupported_error(exc):
                    use_response_format = False
                    changed = True
                    print("当前模型不支持结构化 JSON 输出，正在自动重试并移除该参数")
                if use_temperature and is_temperature_unsupported_error(exc):
                    use_temperature = False
                    changed = True
                    print("当前模型不支持 temperature 参数，正在自动重试并移除该参数")
                if changed and attempt < max_attempts - 1:
                    continue
                raise

        raise RuntimeError("AI 调用在兼容性重试后仍未返回结果")

    async def stream_ai(
        self,
        messages: List[Dict],
        *,
        temperature: float = 0.1,
        max_output_tokens: Optional[int] = None,
        enable_json_output: Optional[bool] = None,
    ):
        """流式调用 Chat Completions API，逐段产出内容。

        每段是 ``{"content": str | None, "reasoning": str | None}``：推理模型会把
        思考过程放在 ``reasoning_content`` 里，这里与最终内容分开返回，调用方可以
        边接收边展示。输出被 ``max_tokens`` 截断时抛出 ``AIResponseTruncatedError``，
        由调用方决定是否提高预算重试。

        仅支持 Chat Completions；请求参数与 ``_call_ai`` 共用同一套兼容处理。
        """
        if not self.is_available():
            raise EmptyAIResponseError("AI 客户端不可用。")

        use_response_format = (
            self.settings.enable_response_format
            if enable_json_output is None
            else enable_json_output
        )
        use_temperature = True
        max_attempts = 4
        if max_output_tokens is None:
            max_output_tokens = (
                getattr(self.settings, "max_output_tokens", None)
                or DEFAULT_MAX_OUTPUT_TOKENS
            )

        for attempt in range(max_attempts):
            request_params = build_ai_request_params(
                CHAT_COMPLETIONS_API_MODE,
                model=self.settings.model_name,
                messages=messages,
                temperature=temperature if use_temperature else None,
                max_output_tokens=max_output_tokens,
                enable_json_output=use_response_format,
            )
            request_params["stream"] = True
            try:
                stream = await self.client.chat.completions.create(**request_params)
            except Exception as exc:
                changed = False
                if use_response_format and is_json_output_unsupported_error(exc):
                    use_response_format = False
                    changed = True
                if use_temperature and is_temperature_unsupported_error(exc):
                    use_temperature = False
                    changed = True
                if changed and attempt < max_attempts - 1:
                    continue
                raise

            content_parts: List[str] = []
            finish_reason = None
            async for chunk in stream:
                choices = getattr(chunk, "choices", None) or []
                if not choices:
                    continue
                choice = choices[0]
                finish_reason = getattr(choice, "finish_reason", None) or finish_reason
                delta = getattr(choice, "delta", None)
                if delta is None:
                    continue
                content = getattr(delta, "content", None)
                reasoning = getattr(delta, "reasoning_content", None)
                if content:
                    content_parts.append(content)
                if content or reasoning:
                    yield {"content": content or None, "reasoning": reasoning or None}

            # 截断时内容不完整，不能当作有效输出交给调用方解析。
            if finish_reason == "length":
                raise AIResponseTruncatedError(
                    f"AI输出被max_tokens上限截断（finish_reason=length），"
                    f"当前预算={max_output_tokens}"
                )
            text = "".join(content_parts).strip()
            if not text:
                raise EmptyAIResponseError("AI 未返回任何内容。")
            return

    def _parse_response(self, response_text: str) -> Optional[Dict]:
        """解析 AI 响应"""
        try:
            return parse_ai_response_json(response_text)
        except json.JSONDecodeError:
            print(f"无法解析 AI 响应: {response_text[:100]}")
            return None
