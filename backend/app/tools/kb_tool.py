# -*- coding: utf-8 -*-
"""知识库检索工具：让 Agent 在诊断时能引用内部文档。"""

from __future__ import annotations

import asyncio
import json
from datetime import date
from typing import get_args

from pydantic import BaseModel, Field

from app.core.config import get_settings
from app.rag.archive_metadata import Component
from app.rag.kb import get_kb
from app.tools.base import ToolContext, ToolInputError, ToolResult, tool

HYBRID_BUDGET_SECONDS = 10  # 给工具整体的 15 秒时限留出 BM25 回退时间。


class KbSearchParams(BaseModel):
    query: str = Field(
        description="检索词，用现象或错误码描述，例如 RegionTooBusy、Impala 内存超限"
    )
    top_k: int = Field(default=5, ge=1, le=10, description="返回几条")
    component: str = Field(
        default="", pattern="^(" + "|".join(get_args(Component)) + ")?$", description="归档适用组件"
    )
    component_version: str = Field(
        default="", max_length=40, description="已经确定的组件版本，可选"
    )
    as_of: date | None = Field(default=None, description="历史复盘时使用此日期以前生效的版本")


@tool(
    name="kb_search",
    description=(
        "检索企业运维知识库（组件手册、错误码、历史处置经验）。"
        "用于回答「这个问题以前怎么处理的」「官方推荐的参数是多少」。"
        "返回结果是文档片段，带 heading_path 和 source，可以引用。"
    ),
    params=KbSearchParams,
)
async def kb_search(
    ctx: ToolContext,
    query: str,
    top_k: int,
    component: str = "",
    component_version: str = "",
    as_of: date | None = None,
) -> ToolResult:
    timed_out = False
    settings = get_settings()
    # 共享部署按调用者的文档范围读取。默认本机模式走已有的知识库对象。
    if ctx.shared or settings.rag_release_manifest:
        from app.rag.release import search_release

        if not settings.rag_release_manifest or (ctx.shared and not ctx.document_scope):
            raise PermissionError("未配置本身份可用的知识库")
        clusters = {ctx.scope.cluster} if ctx.scope else ctx.allowed_clusters
        hits = await asyncio.to_thread(
            search_release,
            query,
            ctx.document_scope or "default",
            top_k,
            clusters=clusters,
            component=component,
            component_version=component_version,
            as_of=as_of,
        )
    else:
        kb = get_kb()
        try:
            hits = await asyncio.wait_for(
                asyncio.to_thread(kb.search, query, top_k), timeout=HYBRID_BUDGET_SECONDS
            )
        except asyncio.TimeoutError:
            # 等向量检索超时后，用同一个知识库的内存 BM25 尽快兜底。
            timed_out = True
            hits = await asyncio.to_thread(kb.search_sparse, query, top_k)
    if not hits:
        raise ToolInputError(
            "知识库没有匹配到内容（检索词：" + query + "）。换个说法或改用错误码重试。"
        )

    result = ToolResult(summary="", data={"hits": []})
    for hit in hits:
        item = hit.to_public()
        for key in ("title", "heading_path", "source"):
            item[key] = item[key][:500]
        result.data["hits"].append(item)
        result.evidence_ids.append(item["evidence_id"])
        if len(json.dumps(result.model_dump(), ensure_ascii=False)) > 6800:
            # 刚追加的这一项让结果超限，正文和编号要成对撤回。
            result.data["hits"].pop()
            result.evidence_ids.pop()
            result.truncated = True
            break
    if not result.evidence_ids:
        raise ToolInputError("最相关的知识库片段超过返回预算，请缩小查询范围")
    result.evidence_id = result.evidence_ids[0]
    result.summary = (
        f"返回 {len(result.evidence_ids)} 段文档。最相关：{hits[0].heading_path or hits[0].title}"[
            :400
        ]
    )
    if timed_out:
        result.summary = "混合检索超时，已返回关键词检索结果。" + result.summary
    return result
