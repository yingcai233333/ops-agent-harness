# -*- coding: utf-8 -*-
"""对话接口（SSE）。

为什么用 SSE 而不是 WebSocket：
  这个场景是**单向**的 —— 客户端发一句话，服务端推进度。
  SSE 是普通 HTTP + 长连接，网关、鉴权、日志、限流全部沿用现有设施；
  WebSocket 要单独做协议升级和心跳，收益为零。

事件设计：前端拿到 step / tool_call / tool_result 就能渲染出「它在干什么」，
而不是让用户盯着一朵转圈等 30 秒。
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, AsyncIterator

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field
from starlette.responses import JSONResponse, StreamingResponse

from app.agent import loop
from app.agent.scope import DiagnosisScope
from app.alerts import policy as alert_policy
from app.api.alerts import load_alert
from app.core.auth import AuthError, resolve
from app.core.config import get_settings
from app.store import chat_store
from app.store.session import run_db
from app.tools import registry

router = APIRouter(tags=["chat"])
logger = logging.getLogger(__name__)


class ChatRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000, description="用户问题")
    conversation_id: str = Field(default="", max_length=36, description="会话 id，留空则新建")
    request_id: str = Field(default="", max_length=100, pattern=r"^[A-Za-z0-9_.:-]*$")
    alert_id: str = Field(default="", pattern=r"^(?:[0-9a-f]{64})?$")
    scope: DiagnosisScope | None = None


def _request_payload(req: ChatRequest) -> str:
    """旧请求没有 queue 字段。新请求只省略未指定的队列，避免跨队列回放。"""
    if req.scope is not None and req.scope.queue is None:
        return req.model_dump_json(exclude={"request_id": True, "scope": {"queue"}})
    return req.model_dump_json(exclude={"request_id"})


def _legacy_payload(req: ChatRequest) -> str | None:
    """还原以前的字段形状，回放已落库的请求指纹。"""
    if req.alert_id or (
        req.scope
        and any(
            value is not None for value in (req.scope.service, req.scope.target, req.scope.metrics)
        )
    ):
        return None
    return req.model_dump_json(
        exclude={
            "request_id": True,
            "alert_id": True,
            "scope": {"service", "role", "queue", "metrics"},
        }
    )


def _sse(event: str, data: dict[str, Any]) -> str:
    """SSE 帧格式。data 必须是单行 JSON —— 里面不能有裸换行，否则会被当成帧结束。"""
    return (
        "event: " + event + "\ndata: " + json.dumps(data, ensure_ascii=False, default=str) + "\n\n"
    )


@router.post("/chat/stream")
async def chat_stream(req: ChatRequest, request: Request):
    """跑一次诊断，把过程实时推给前端。

    实现要点：Agent 循环和 SSE 生成器跑在不同的执行上下文里，
    用一个队列把「生产事件」和「消费事件」解耦。
    直接 yield 会要求把整个 Agent 写成生成器，那样很难读也不好测。
    """
    # 先过鉴权再建流：身份不合法直接 401，不进 Agent，也不浪费模型调用
    try:
        auth = await run_db(lambda: resolve(request.headers.get("X-API-Key", "")))
    except AuthError as exc:
        return JSONResponse(status_code=401, content={"code": "UNAUTHORIZED", "message": str(exc)})

    # 例如「最近 20 分钟」在入口换成一对固定时间，避免三个工具各用自己的当前时钟。
    # scope 缩小本轮查询范围，访问权限仍由 auth.clusters 决定。
    alert = await load_alert(req.alert_id, auth) if req.alert_id else None
    conversation_id = req.conversation_id
    owner = auth.user_id
    scope = req.scope.freeze() if req.scope is not None else None
    if alert is not None:
        # 告警 ID 经过授权后才绑定会话。查询窗口从告警记录恢复，追问不能传 scope 替换。
        if scope is not None or (conversation_id and conversation_id != alert.conversation_id):
            return JSONResponse(
                status_code=422,
                content={"code": "ALERT_SCOPE", "message": "告警会话的范围由服务端确定"},
            )
        if not alert.conversation_id:
            return JSONResponse(
                status_code=409, content={"code": "ALERT_PENDING", "message": "告警报告尚未生成"}
            )
        conversation_id = alert.conversation_id
        owner = alert_policy.incident_owner(alert)
        scope = alert_policy.scope_for(alert)
    if scope is not None:
        if scope.cluster not in auth.clusters:
            return JSONResponse(
                status_code=403, content={"code": "FORBIDDEN", "message": "集群不在授权范围"}
            )
        if any(registry.get(name) is None for name in (scope.tools or [])):
            return JSONResponse(
                status_code=422, content={"code": "UNKNOWN_TOOL", "message": "范围包含未知工具"}
            )
    settings = get_settings()
    if alert is not None and settings.rag_release_manifest:
        # 首报先专注于监控观测。后续追问可以查已发布的同集群案例。
        if auth.allowed_tools is None or "kb_search" in auth.allowed_tools:
            scope = scope.model_copy(update={"tools": [*scope.tools, "kb_search"]})
    queue: asyncio.Queue[tuple[str, dict[str, Any]] | None] = asyncio.Queue()

    async def emit(event: str, data: dict[str, Any]) -> None:
        await queue.put((event, data))

    async def worker() -> None:
        # 授权范围来自身份，不来自请求参数 —— 客户端说自己能看哪个集群不算数
        clusters = [scope.cluster] if scope is not None else auth.clusters
        ctx = auth.tool_context(conversation_id, scope)
        if alert is not None:
            ctx.evidence_source = alert.evidence_source
        claim = None
        claim_task: asyncio.Task[chat_store.Claim] | None = None
        deadline = asyncio.get_running_loop().time() + settings.diagnosis_timeout
        try:
            if req.request_id:
                # request_id 定位同一次提交，payload 用来判断重试时问题和范围有没有变。
                # 这里保留原请求中的 minutes，重试时新算的绝对时间不会改变请求指纹。
                payload = _request_payload(req)
                claim_task = asyncio.create_task(
                    run_db(
                        lambda: chat_store.claim_turn(
                            auth.user_id,
                            req.request_id,
                            payload,
                            settings.diagnosis_timeout + 30,
                            legacy_payload=_legacy_payload(req),
                        )
                    )
                )
                claim = await asyncio.shield(claim_task)
                claim_task = None
                if claim.status == "replayed":
                    # 已完成的请求直接返回保存过的 done 数据，前端从 final 字段恢复结论。
                    await emit("done", {**claim.response, "replayed": True})
                    return
                if claim.status != "claimed":
                    await emit(
                        "error",
                        {
                            "code": "REQUEST_CONFLICT"
                            if claim.status == "conflict"
                            else "REQUEST_IN_PROGRESS",
                            "message": "请求标识已被使用。同内容的执行中请求可稍后重试。",
                        },
                    )
                    return
            # 普通追问和告警追问带上最近几轮。单独指定的普通诊断范围可能对应另一次故障，跳过历史。
            history: list[dict] = []
            if conversation_id and (scope is None or alert is not None):
                try:
                    async with asyncio.timeout_at(deadline):
                        prev = await run_db(
                            lambda: chat_store.load_messages(
                                conversation_id,
                                limit=8,
                                user_id=owner,
                                recent=True,
                            )
                        )
                    history = chat_store.to_llm_history(prev)
                except Exception:  # noqa: BLE001 —— 拿不到历史不该影响本轮
                    logger.warning("读取会话历史失败，继续本轮诊断")

            result = await loop.run(
                req.question,
                ctx=ctx,
                clusters=clusters,
                emit=emit,
                history=history,
                gateway=getattr(request.app.state, "model_gateway", None),
                deadline=deadline,
            )

            # 跑完再落库：中途崩溃不会留下半条记录。
            # 落库失败不影响本次回答，但要能在日志里看到。
            meta = chat_store.turn_metadata(result)
            if alert is not None:
                meta["requested_by"] = auth.actor
            response = {
                "ok": result.ok,
                "reason": result.reason,
                "steps": result.steps,
                "problems": result.problems[:3],
                "final": result.final,
                "conversation_id": "",
                "saved": False,
            }

            def persist() -> dict:
                def save(cid: str) -> dict:
                    if claim is not None:
                        return chat_store.complete_turn(
                            claim, cid, owner, req.question, meta, response
                        )
                    saved = chat_store.save_turn(cid, owner, req.question, result.final, meta)
                    return {**response, "conversation_id": saved, "saved": True}

                try:
                    return save(conversation_id)
                except chat_store.ConversationForbidden:
                    if alert is not None:
                        raise
                    return save("")

            try:
                # final 代表护栏通过。done 里的 saved 还要等数据库事务提交后才能确定。
                if result.reason != "run_timeout":
                    response = await run_db(persist)
                    if response["saved"]:
                        claim = None
            except Exception as exc:  # noqa: BLE001 —— 落库失败不该让回答丢失
                logger.warning("会话落库失败：%s", type(exc).__name__)

            await emit("done", response)
        except asyncio.CancelledError:
            # HTTP 已断开时，数据库线程可能刚写入租约。等领取结果回来，再由 finally 释放。
            if claim_task is not None:
                try:
                    claim = await claim_task
                except Exception as exc:
                    logger.warning("断开后的租约领取失败：%s", type(exc).__name__)
            raise
        except Exception as exc:  # noqa: BLE001 —— 必须让前端收到错误，而不是连接静默断掉
            logger.warning("诊断失败：%s", type(exc).__name__)
            await queue.put(
                (
                    "error",
                    {
                        "code": type(exc).__name__,
                        "message": "诊断请求失败，可稍后重试",
                    },
                )
            )
        finally:
            if claim is not None and claim.status == "claimed":
                try:
                    await run_db(lambda: chat_store.release_turn(claim))
                except Exception as exc:
                    logger.warning("请求租约释放失败：%s", type(exc).__name__)
            await queue.put(None)

    async def stream() -> AsyncIterator[str]:
        task = asyncio.create_task(worker())
        try:
            while True:
                try:
                    item = await asyncio.wait_for(
                        queue.get(), timeout=settings.sse_heartbeat_seconds
                    )
                except TimeoutError:
                    # SSE 注释帧用于保活，前端不会把它解析成诊断事件。
                    yield ": heartbeat\n\n"
                    continue
                if item is None:
                    break
                yield _sse(item[0], item[1])
        finally:
            if not task.done():
                task.cancel()

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            # 关掉 nginx 缓冲，否则事件会被攒着一起发，前端就看不到进度了
            "X-Accel-Buffering": "no",
        },
    )
