# -*- coding: utf-8 -*-
"""工具契约与注册表的测试。

跑法：
    cd backend && python tests/test_tools.py

为什么用独立脚本而不是 pytest：这个项目要求零测试框架依赖，
脚本跑完返回退出码，CI 里一样能用。
"""

from __future__ import annotations

import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pydantic import BaseModel, Field

from app.tools import registry
from app.tools.base import Tool, ToolContext, ToolResult

OK = 0
BAD = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global OK, BAD
    if cond:
        OK += 1
        print("  [PASS] " + name)
    else:
        BAD += 1
        print("  [FAIL] " + name + ("  <- " + detail if detail else ""))


# ---- 造一个测试工具 ----
class EchoParams(BaseModel):
    cluster: str = Field(description="集群名")
    text: str = Field(default="hello", description="要回显的文字")


async def _echo(ctx: ToolContext, cluster: str, text: str) -> ToolResult:
    ctx.ensure_cluster(cluster)
    return ToolResult(summary="回声：" + text, data={"text": text}, evidence_id="echo:" + cluster)


async def _boom(ctx: ToolContext, cluster: str, text: str) -> ToolResult:
    raise ValueError("故意炸的")


async def _slow(ctx: ToolContext, cluster: str, text: str) -> ToolResult:
    await asyncio.sleep(2)
    return ToolResult(summary="不该走到这里", evidence_id="slow")


def build(name: str, fn, timeout_ms: int = 500) -> Tool:
    return Tool(name=name, description="测试用", params=EchoParams, fn=fn, timeout_ms=timeout_ms)


async def main() -> int:
    registry.clear()

    print("注册表")
    t1 = build("echo", _echo)
    registry.register(t1)
    check("注册成功", registry.get("echo") is t1)
    try:
        registry.register(build("echo", _echo))
        check("重名应报错", False, "没有报错")
    except RuntimeError:
        check("重名应报错", True)

    print("schema")
    schema = t1.openai_schema()
    check("是 function 形状", schema["type"] == "function")
    check("名字正确", schema["function"]["name"] == "echo")
    props = schema["function"]["parameters"]["properties"]
    check("参数都在", set(props) == {"cluster", "text"}, str(list(props)))
    check("必填只有 cluster", schema["function"]["parameters"]["required"] == ["cluster"])

    print("分派与授权")
    ctx = ToolContext(allowed_clusters={"hbase-prod"})

    r = await registry.dispatch("no_such_tool", {}, ctx)
    check("未知工具返回结构化错误", r["code"] == "UNKNOWN_TOOL", str(r))

    r = await registry.dispatch("echo", {}, ctx)
    check("缺参数被拦", r["code"] == "INVALID_ARGS", str(r))

    r = await registry.dispatch("echo", {"cluster": "impala-prod"}, ctx)
    check("越权集群被拒", r["code"] == "FORBIDDEN", str(r))

    r = await registry.dispatch("echo", {"cluster": "hbase-prod", "text": "hi"}, ctx)
    check("正常调用通过", r.get("evidence_id") == "echo:hbase-prod", str(r))
    check("evidence_id 必带", bool(r.get("evidence_id")))

    print("异常与超时")
    registry.register(build("boom", _boom))
    r = await registry.dispatch("boom", {"cluster": "hbase-prod"}, ctx)
    check("工具抛异常被兜住", r["code"] == "ValueError", str(r))

    registry.register(build("slow", _slow, timeout_ms=200))
    r = await registry.dispatch("slow", {"cluster": "hbase-prod"}, ctx)
    check("超时被拦", r["code"] == "TOOL_TIMEOUT", str(r))

    print("截断")

    class BigParams(BaseModel):
        cluster: str

    async def _big(ctx: ToolContext, cluster: str) -> ToolResult:
        return ToolResult(summary="大结果", data={"blob": "x" * 20000}, evidence_id="big:1")

    big = Tool(name="big", description="大", params=BigParams, fn=_big, max_payload_chars=1000)
    registry.register(big)
    r = await registry.dispatch("big", {"cluster": "hbase-prod"}, ctx)
    check("超长结果被截断标记", r.get("truncated") is True, str(r)[:120])

    print()
    print("共 " + str(OK + BAD) + " 项，通过 " + str(OK) + " 项，失败 " + str(BAD) + " 项")
    return 0 if BAD == 0 else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
