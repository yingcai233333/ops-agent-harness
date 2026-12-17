# -*- coding: utf-8 -*-
"""工具注册表。

只做三件事：登记、按名取、统一分派。

登记和展示工具不会授予权限。dispatch 检查名称，Tool.run 仍核对参数和本轮范围。
"""

from __future__ import annotations

from typing import Any, Iterable

from app.tools.base import Tool, ToolContext, ToolError
from app.tools.execution import Attempt

_REGISTRY: dict[str, Tool] = {}


def register(tool_obj: Tool) -> None:
    """登记一个工具。重名直接报错 —— 静默覆盖是最难查的一类 bug。"""
    if tool_obj.name in _REGISTRY:
        raise RuntimeError("工具重名：" + tool_obj.name)
    _REGISTRY[tool_obj.name] = tool_obj


def get(name: str) -> Tool | None:
    return _REGISTRY.get(name)


def all_tools() -> list[Tool]:
    return list(_REGISTRY.values())


def names() -> list[str]:
    return sorted(_REGISTRY)


def clear() -> None:
    """仅供测试使用。"""
    _REGISTRY.clear()


def schemas(
    only: Iterable[str] | None = None, *, archive_filters: bool = True, window_only: bool = False
) -> list[dict[str, Any]]:
    """给 API 用的 tools 数组。

    only 用于「专科 Agent 只挂自己的工具」—— 工具越少，模型选错概率越低。
    """
    picked = set(only) if only is not None else None
    out = []
    for name in names():
        if picked is not None and name not in picked:
            continue
        tool = _REGISTRY[name]
        fields = tool.params.model_fields
        if window_only and "cluster" in fields and not {"start_at", "end_at"} <= fields.keys():
            # 健康快照不能回答历史窗口问题。只减少误选，真正的范围校验仍在 Tool.run。
            continue
        schema = tool.openai_schema()
        if name == "kb_search" and not archive_filters:
            # 文件知识库用不到这些参数。保持旧的工具体积，给小窗口留出工具回填的空间。
            properties = schema["function"]["parameters"]["properties"]
            for field in ("component", "component_version", "as_of"):
                properties.pop(field, None)
        out.append(schema)
    return out


async def dispatch(
    name: str, args: dict[str, Any], ctx: ToolContext, *, attempt: Attempt | None = None
) -> dict[str, Any]:
    """执行一个工具调用。

    模型可能调不存在的工具、传非法的集群、或者工具本身炸了 ——
    这三种情况都变成结构化错误回灌，不允许中断循环。
    """
    tool_obj = _REGISTRY.get(name)
    if not ctx.permits_tool(name):
        return ToolError(code="TOOL_FORBIDDEN", message="本轮不允许调用该工具").model_dump()
    if tool_obj is None:
        return ToolError(
            code="UNKNOWN_TOOL",
            message="没有这个工具：" + name,
            hint="可用工具：" + "、".join(names()),
        ).model_dump()

    return await tool_obj.run(args, ctx, attempt=attempt)
