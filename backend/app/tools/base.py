# -*- coding: utf-8 -*-
"""工具的运行时契约。

三条硬规则，写在这里而不是每个工具里，是因为**忘掉一次就会出事故**：

1. 成功必须带 evidence_id —— 结论要能追溯回这一条数据
2. 失败必须结构化 —— 变成 ToolError 回灌给模型，绝不抛给循环
3. 集群必须过白名单 —— 模型给的集群名不可信，只认权限表
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from pydantic import BaseModel, ValidationError
from sqlalchemy.exc import TimeoutError as PoolTimeout

if TYPE_CHECKING:
    from app.agent.scope import DiagnosisScope
    from app.tools.execution import Attempt


class ToolInputError(Exception):
    """参数能解析、但语义不成立（对象不存在、指标名不对）。

    和 Exception 分开，因为它的归因完全不同：
    这是我们期望模型自己纠正的错误，不该报成「工具内部出错」——
    后者会让模型以为换工具才行，前者它会改参数重试。
    """


class ToolNoData(ToolInputError):
    """查询条件有效，但指定窗口没有样本。"""

    def __init__(self, message: str, data: dict[str, Any]) -> None:
        super().__init__(message)
        self.data = data


class ToolError(BaseModel):
    """工具失败的统一形状。把 hint 给足，模型才有调整的依据。"""

    code: str
    message: str
    hint: str = ""


class ToolResult(BaseModel):
    """工具成功的统一形状。

    summary 给模型看（短、可读），data 给它看细节，evidence_id 给我们做证据链。
    """

    summary: str
    data: dict[str, Any] = {}
    evidence_id: str = ""
    # 一次调用可能带出多条可引用证据（比如知识库命中 5 段文档，
    # 模型引用第 2 条也是合法的）。只报第一条会让护栏把正常引用判成编造。
    evidence_ids: list[str] = []
    truncated: bool = False


@dataclass
class ToolContext:
    """一次工具调用的上下文。

    allowed_clusters 来自用户权限，**不是**来自请求参数。
    trace 由上层注入，工具只往里追加，不自己落库。
    """

    allowed_clusters: set[str] = field(default_factory=set)
    user_id: str = ""
    conversation_id: str = ""
    trace: list[dict[str, Any]] = field(default_factory=list)
    scope: DiagnosisScope | None = None
    allowed_tools: frozenset[str] | None = None
    document_scope: str | None = None
    shared: bool = False
    evidence_source: str = ""

    def permits_tool(self, name: str) -> bool:
        if self.allowed_tools is not None and name not in self.allowed_tools:
            return False
        return self.scope is None or self.scope.tools is None or name in self.scope.tools

    def ensure_cluster(self, cluster: str) -> None:
        """集群白名单校验。不在白名单里直接拒绝。"""
        if not cluster:
            raise PermissionError("缺少集群参数")
        if cluster not in self.allowed_clusters:
            raise PermissionError(
                "无权访问集群 " + cluster + "，可用：" + "、".join(sorted(self.allowed_clusters))
            )


class Tool:
    """一个工具的运行时表示。

    参数用 Pydantic 模型声明，schema 由它生成 —— 和旧项目的教训一致：
    参数只写一处，改签名就是改 schema，结构上不可能脱节。
    """

    def __init__(
        self,
        *,
        name: str,
        description: str,
        params: type[BaseModel],
        fn: Callable[..., Awaitable[ToolResult | dict[str, Any]]],
        side_effect: bool = False,
        timeout_ms: int = 15000,
        max_payload_chars: int = 8000,
        fixed_window_read: bool = False,
    ) -> None:
        self.name = name
        self.description = description
        self.params = params
        self.fn = fn
        self.side_effect = side_effect
        self.timeout_ms = timeout_ms
        self.max_payload_chars = max_payload_chars
        self.fixed_window_read = fixed_window_read

    # ---- 给模型看的形状 ----
    def openai_schema(self) -> dict[str, Any]:
        schema = self.params.model_json_schema()
        # Pydantic 会给顶层和每个属性都带上 title，可空字段还会包一层 anyOf[..., null]；
        # 去掉冗余结构既省 token，也能兼容不支持 anyOf 的本地/三方模型网关。
        schema.pop("title", None)
        for prop in (schema.get("properties") or {}).values():
            if not isinstance(prop, dict):
                continue
            prop.pop("title", None)
            # 可选参数本身不在 required 里，去掉多余的 default: null 进一步压缩请求字节
            if prop.get("default") is None and "default" in prop:
                prop.pop("default")
            # 把 Pydantic 给 T | None 生成的 anyOf: [T, null] 拍平成 T，减少冗余嵌套
            any_of = prop.get("anyOf")
            if isinstance(any_of, list) and len(any_of) == 2:
                non_null = [item for item in any_of if item != {"type": "null"}]
                if len(non_null) == 1 and isinstance(non_null[0], dict):
                    prop.pop("anyOf")
                    prop.update(non_null[0])
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": schema,
            },
        }

    # ---- 真正执行 ----
    async def run(
        self, raw_args: dict[str, Any], ctx: ToolContext, *, attempt: Attempt | None = None
    ) -> dict[str, Any]:
        """执行工具。任何异常都转成结构化错误，绝不向外抛。"""
        try:
            args = self.params(**raw_args)
        except ValidationError as exc:
            return ToolError(
                code="INVALID_ARGS",
                message=str(exc.errors(include_input=not ctx.shared, include_url=False)[:3]),
                hint="请按工具 schema 重新传参",
            ).model_dump()

        try:
            if not ctx.permits_tool(self.name) or (ctx.shared and self.side_effect):
                return ToolError(code="TOOL_FORBIDDEN", message="本轮不允许调用该工具").model_dump()
            arguments = args.model_dump()
            fields = self.params.model_fields
            if "cluster" in fields and (ctx.shared or self.fixed_window_read):
                ctx.ensure_cluster(arguments["cluster"])
            # 参数通过类型校验后，再核对本轮范围。这里退出时还未调用 self.fn。
            # fields 中有起止字段，才说明该工具支持按明确的绝对时间窗查询。
            if ctx.scope is not None and not ctx.scope.accepts(
                arguments,
                tool_name=self.name,
                windowed={"start_at", "end_at"} <= fields.keys(),
                cluster_tool="cluster" in fields,
            ):
                return ToolError(
                    code="OUT_OF_SCOPE",
                    message="工具参数超出本轮范围",
                    hint="按本轮指定的集群、时间窗、服务、角色和指标查询",
                ).model_dump()
            # 参数和权限已核对。不能让重复检测代替鉴权，也不复用上次的证据编号。
            if attempt is not None:
                if (
                    self.fixed_window_read
                    and not self.side_effect
                    and attempt.repeats_fixed_read(self.name, arguments)
                ):
                    return ToolError(
                        code="REPEATED_CALL",
                        message="同一窗口两次查询结果相同，本次未再次查询",
                        hint="使用已有证据作答或改查其他获准的证据。若需等待新数据，请稍后发起新一轮。",
                    ).model_dump()
                attempt.started = True
            result = await asyncio.wait_for(
                self.fn(ctx=ctx, **arguments), timeout=self.timeout_ms / 1000
            )
        except asyncio.TimeoutError:
            return ToolError(
                code="TOOL_TIMEOUT",
                message="工具执行超过 " + str(self.timeout_ms) + "ms",
                hint="换个时间窗或换工具；不要重复同样的调用",
            ).model_dump()
        except PoolTimeout:
            return ToolError(
                code="DB_POOL_TIMEOUT",
                message="数据库连接池繁忙，等待连接超时",
                hint="保留已完成的查询结果，提示用户稍后重试，避免立即重复调用",
            ).model_dump()
        except PermissionError as exc:
            return ToolError(
                code="FORBIDDEN",
                message=str(exc),
                hint="停止查询，说明指定集群不可访问，禁止改查其他集群",
            ).model_dump()
        except ToolNoData as exc:
            error = ToolError(code="INVALID_INPUT", message=str(exc)).model_dump()
            error["reason"] = "no_data"
            error["data"] = exc.data
            return error
        except ToolInputError as exc:
            return ToolError(
                code="INVALID_INPUT",
                message=str(exc),
                hint="按提示修正参数后重试；不要换个工具绕过",
            ).model_dump()
        except Exception as exc:  # noqa: BLE001 —— 兜底是设计的一部分
            return ToolError(
                code=type(exc).__name__,
                message="工具内部出错" if ctx.shared else str(exc)[:300],
                hint="工具内部出错，换个思路或换工具",
            ).model_dump()

        payload = result if isinstance(result, dict) else result.model_dump()
        return self._truncate(payload)

    def _truncate(self, payload: dict[str, Any]) -> dict[str, Any]:
        """统一截断。超长不是丢数据，是标记后交给上层存档。"""
        text = json.dumps(payload, ensure_ascii=False, default=str)
        if len(text) <= self.max_payload_chars:
            return payload
        payload = dict(payload)
        payload["data"] = {
            "_omitted": "结果过长，已截断",
            "preview": text[: self.max_payload_chars // 2],
        }
        payload["truncated"] = True
        payload["summary"] = str(payload.get("summary", ""))[:500] + "（结果过长已截断）"
        return payload


def tool(
    *,
    name: str,
    description: str,
    params: type[BaseModel],
    side_effect: bool = False,
    timeout_ms: int = 15000,
    fixed_window_read: bool = False,
) -> Callable[[Callable[..., Awaitable[Any]]], Tool]:
    """装饰器：把函数变成 Tool 并登记到注册表。

    用装饰器而不是手动 register()，是为了「定义即注册」——
    加载模块就完成了注册，不存在忘记登记的分支。
    """

    def wrapper(fn: Callable[..., Awaitable[Any]]) -> Tool:
        from app.tools.registry import register

        t = Tool(
            name=name,
            description=description,
            params=params,
            fn=fn,
            side_effect=side_effect,
            timeout_ms=timeout_ms,
            fixed_window_read=fixed_window_read,
        )
        register(t)
        return t

    return wrapper
