"""
对话找商品接口：用自然语言在历史商品库里检索。

前端提交本轮消息和上一轮已确认的条件；后端调用已配置的模型理解条件变化，
校验后查询本地历史商品库。模型超时、输出无效或查询失败时返回错误，
前端保留上一轮条件并允许重试。
"""
import logging
from typing import Literal, Optional

from fastapi import APIRouter, HTTPException, Response
from fastapi.sse import EventSourceResponse, ServerSentEvent
from pydantic import BaseModel, Field

from src.services.history_search_service import (
    DEFAULT_SORT_BY,
    DEFAULT_SORT_ORDER,
    HistorySearchError,
)
from src.services.result_chat_service import handle_chat, normalize_conditions
from src.services import result_chat_service


logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/results", tags=["results"])

DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 100
MAX_MESSAGE_LENGTH = 1000


class ChatKeywordCondition(BaseModel):
    """文字类条件：任一候选写法命中即满足，排除写法出现即不计入。"""

    label: str = Field(min_length=1, max_length=40)
    phrases: list[str] = Field(min_length=1)
    exclude: list[str] = Field(default_factory=list)


class ChatSpecCondition(BaseModel):
    """容量类条件：memory / storage，以 GB 计。"""

    kind: Literal["memory", "storage"]
    value: float = Field(gt=0)


class ChatConditions(BaseModel):
    """上一轮已确认的完整检索条件。"""

    task_name: Optional[str] = None
    min_price: Optional[float] = Field(default=None, ge=0)
    max_price: Optional[float] = Field(default=None, ge=0)
    include_hidden: bool = False
    only_available: bool = False
    keywords: list[ChatKeywordCondition] = Field(default_factory=list)
    specs: list[ChatSpecCondition] = Field(default_factory=list)


class ChatRequest(BaseModel):
    # 本轮用户消息；为空表示不调用模型，只按条件重新查询（翻页、切换排序）。
    message: str = Field(default="", max_length=MAX_MESSAGE_LENGTH)
    conditions: ChatConditions = Field(default_factory=ChatConditions)
    page: int = Field(default=1, ge=1)
    limit: int = Field(default=DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE)
    sort_by: Literal["price", "crawl_time"] = DEFAULT_SORT_BY
    sort_order: Literal["asc", "desc"] = DEFAULT_SORT_ORDER


def _dump_conditions(conditions: ChatConditions) -> dict:
    if hasattr(conditions, "model_dump"):
        return conditions.model_dump()
    return conditions.dict()


def _error(status_code: int, message: str, reason: str) -> HTTPException:
    return HTTPException(status_code=status_code, detail={"message": message, "reason": reason})


@router.post("/chat/stream", response_class=EventSourceResponse)
async def chat_search_stream(body: ChatRequest, response: Response):
    """流式版「对话找商品」，以 Server-Sent Events 返回。

    事件：``stage``（进度）、``thinking``（模型的思考过程）、``result``（与
    ``/chat`` 的响应结构相同）。模型或查询出错时以 ``error`` 事件结束，前端保留
    上一轮条件并提示重试。
    """
    try:
        previous = normalize_conditions(_dump_conditions(body.conditions))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"检索条件无效: {exc}")

    # 事件逐条产出，由 FastAPI 编码成 SSE；不让代理缓冲响应。
    response.headers["Cache-Control"] = "no-cache"
    response.headers["X-Accel-Buffering"] = "no"

    try:
        async for event in result_chat_service.stream_chat(
            message=body.message,
            conditions=previous,
            page=body.page,
            limit=body.limit,
            sort_by=body.sort_by,
            sort_order=body.sort_order,
        ):
            yield ServerSentEvent(event=event["event"], data=event["data"])
    except result_chat_service.ResultChatError as exc:
        logger.warning("对话找商品（流式）失败 [%s]: %s", exc.reason, exc)
        yield ServerSentEvent(event="error", data={"message": str(exc), "reason": exc.reason})
    except HistorySearchError as exc:
        logger.exception("对话找商品（流式）读取历史商品库失败")
        yield ServerSentEvent(
            event="error", data={"message": str(exc), "reason": "storage_error"}
        )
    except Exception:
        logger.exception("对话找商品（流式）查询失败")
        yield ServerSentEvent(
            event="error",
            data={"message": "查询历史商品失败，请重试。", "reason": "query_failed"},
        )


@router.post("/chat")
async def chat_search(body: ChatRequest):
    """处理一轮「对话找商品」。

    与其它 /api/results 接口遵循相同的访问规则（由前端登录校验把关）。
    响应里的标题、价格、链接和匹配依据全部取自本地保存的商品记录。
    """
    try:
        previous = normalize_conditions(_dump_conditions(body.conditions))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"检索条件无效: {exc}")

    try:
        return await result_chat_service.handle_chat(
            message=body.message,
            conditions=previous,
            page=body.page,
            limit=body.limit,
            sort_by=body.sort_by,
            sort_order=body.sort_order,
        )
    except result_chat_service.ResultChatError as exc:
        logger.warning("对话找商品失败 [%s]: %s", exc.reason, exc)
        raise _error(exc.status_code, str(exc), exc.reason)
    except HistorySearchError as exc:
        logger.exception("对话找商品读取历史商品库失败")
        raise _error(503, str(exc), "storage_error")
    except Exception as exc:  # 数据库查询等未知异常同样不让上一轮条件丢失
        logger.exception("对话找商品查询失败")
        raise _error(500, f"查询历史商品失败，请重试。", "query_failed")
