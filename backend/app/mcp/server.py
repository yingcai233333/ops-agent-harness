# -*- coding: utf-8 -*-
"""MCP Server：把已有的工具通过 Model Context Protocol 暴露出去。

为什么做这件事：
  现在的能力只能被我们自己的前端用。走 MCP 之后，Claude Desktop、Copilot、
  Cursor 这些客户端可以直接连上来调 —— 一次开发，处处可用。

版本适配：mcp 2.x 把 FastMCP 改名成了 MCPServer，Tool 的字段也从 inputSchema
改成了 input_schema。这里按 2.x 写。

stdio 传输由 MCP SDK 2.3 管理标准输出与协议帧。
"""

from __future__ import annotations

import json
from contextvars import ContextVar
from typing import Any

import mcp.types as types
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse

from app.core.auth import AuthContext, AuthError, resolve
from app.core.config import get_settings
from app.tools import registry
from app.tools.base import ToolContext, ToolError, ToolResult

MAX_RESULT_BYTES = 20_000
_PRINCIPAL: ContextVar[AuthContext | None] = ContextVar("mcp_principal", default=None)
OUTPUT_SCHEMA = {
    "type": "object",
    "anyOf": [ToolResult.model_json_schema(), ToolError.model_json_schema()],
}

INSTRUCTIONS = """大数据集群（CDP）故障诊断助手，覆盖 HBase / Impala / HDFS / YARN。

工具分工：
  cm_cluster_health / cm_service_status  看整体健康，先从这里开始
  cm_tsquery                             查时序指标，判断突发还是缓慢恶化
  hdfs_datanode_io / yarn_queue_pressure 看写块或排队峰值及同时刻的伴随指标
  query_logs                             查日志，确认异常类型
  kb_search                              查运维知识库，拿标准处置方案
"""


class OpsAgentMCP(MCPServer):
    """继承 MCPServer，把 list_tools / call_tool 直接接到我们的注册表。

    不用 add_tool 逐个注册：我们的工具是运行时注册的，
    重写这两个钩子比给每个工具造一个包装函数更直接。
    """

    async def list_tools(self) -> list[types.Tool]:
        out: list[types.Tool] = []
        auth = _PRINCIPAL.get()
        for t in registry.all_tools():
            if get_settings().shared_deployment and (
                auth is None or t.name not in (auth.allowed_tools or ()) or t.side_effect
            ):
                continue
            schema = t.params.model_json_schema()
            schema.pop("title", None)
            out.append(
                types.Tool(
                    name=t.name,
                    description=t.description,
                    input_schema=schema,
                    output_schema=OUTPUT_SCHEMA,
                )
            )
        return out

    async def call_tool(
        self, name: str, arguments: dict[str, Any], context: Any = None
    ) -> types.CallToolResult:
        auth = _PRINCIPAL.get()
        if auth is not None:
            ctx = auth.tool_context()
        elif get_settings().shared_deployment:
            return _as_tool_result(
                ToolError(code="UNAUTHORIZED", message="需要共享 MCP 身份").model_dump()
            )
        else:
            ctx = ToolContext(allowed_clusters=_allowed_clusters(), user_id="mcp-client")
        result = await registry.dispatch(name, arguments or {}, ctx)
        return _as_tool_result(result)


def _as_tool_result(result: dict[str, Any]) -> types.CallToolResult:
    def encode(data: dict[str, Any]) -> str:
        return json.dumps(
            data, ensure_ascii=False, default=str, allow_nan=False, separators=(",", ":")
        )

    try:
        text = encode(result)
    except (TypeError, ValueError):
        result = ToolError(
            code="INVALID_TOOL_RESULT", message="工具结果无法编码为 JSON"
        ).model_dump()
        text = encode(result)
    if len(text.encode("utf-8")) > MAX_RESULT_BYTES:
        if "code" in result:
            result = ToolError(
                code=str(result["code"])[:80], message="工具错误详情超出预算"
            ).model_dump()
        else:
            result = ToolResult(
                summary="结果超出 MCP 返回预算，请缩小查询范围后重试", truncated=True
            ).model_dump()
        text = encode(result)
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=text)],
        structured_content=json.loads(text),
        is_error="code" in result,
    )


def _allowed_clusters() -> set[str]:
    """MCP 侧没有登录体系，白名单从库里读。读不到就拒绝一切，宁可失败也不越权。"""
    try:
        from sqlalchemy import select

        from app.store.models import Cluster
        from app.store.session import session_scope

        with session_scope() as s:
            names = set(s.scalars(select(Cluster.name)).all())
        return names
    except Exception:  # noqa: BLE001
        return set()


def build() -> OpsAgentMCP:
    return OpsAgentMCP(name="ops-agent", instructions=INSTRUCTIONS)


def shared_app():
    settings = get_settings()
    if not settings.shared_deployment or not settings.shared_mcp_enabled:
        raise RuntimeError("共享 MCP 未启用")
    hosts = [host.strip() for host in settings.shared_mcp_hosts.split(",") if host.strip()]
    security = TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=hosts)
    app = build().streamable_http_app(
        stateless_http=True,
        json_response=True,
        transport_security=security,
        max_request_body_size=65536,
    )

    async def authorized(scope, receive, send):
        if scope["type"] != "http":
            await app(scope, receive, send)
            return
        request = Request(scope)
        try:
            auth = resolve(request.headers.get("X-API-Key", ""))
        except AuthError:
            response = JSONResponse({"code": "UNAUTHORIZED"}, status_code=401)
            await response(scope, receive, send)
            return
        token = _PRINCIPAL.set(auth)
        try:
            await app(scope, receive, send)
        finally:
            _PRINCIPAL.reset(token)

    return authorized


def main() -> None:
    if get_settings().shared_deployment:
        raise RuntimeError("共享部署请使用 app.mcp.server:shared_app 工厂")
    build().run("stdio")


if __name__ == "__main__":
    main()
