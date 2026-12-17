"""CDP 的裁剪规则。关键读数、日志和文档的引用必须与可见内容一起收缩。"""

from __future__ import annotations

import json
from typing import Any

from app.agent.turn import tool_content

# 工具明细可重查。裁剪时尽量保留原查询范围、关键事实和已有的样本覆盖信息。
KEEP_DATA_FIELDS = {
    "cluster",
    "service",
    "role",
    "level",
    "entity_type",
    "entity",
    "metric",
    "keyword",
    "window_start",
    "window_end",
    "minutes",
    "latest_sample_at",
    "first_sample_at",
    "first",
    "last",
    "peak",
    "peak_at",
    "sample_count",
    "available_metrics",
    "sampling",
    "requested_entity",
    "total",
    "count_scope",
    "first_critical",
    "returned_count",
    "has_more",
}


def compact_tool_message(message: dict[str, Any], *, keep_excerpt: bool) -> dict[str, Any]:
    payload = json.loads(message["content"])
    data = payload.get("data")
    if not isinstance(data, dict):
        return message
    kb_hits = data.get("hits")
    is_kb = isinstance(kb_hits, list) and str(payload.get("evidence_id", "")).startswith("kb:")
    log_rows = data.get("logs")
    is_log_detail = isinstance(log_rows, list)
    is_log_summary = str(payload.get("evidence_id", "")).startswith("logsum:")
    # 第一轮尝试保留短摘，第二轮只对带短摘的知识库和日志详情进一步缩减。
    if not keep_excerpt and not (is_kb or is_log_detail):
        return message

    previous_refs = (payload.get("evidence_id"), payload.get("evidence_ids"))
    kept = {}
    for key, value in data.items():
        if key in KEEP_DATA_FIELDS:
            kept[key] = value
    if str(payload.get("evidence_id", "")).startswith("infra:"):
        # 排名裁剪后不能保留其它节点的最新时间。旧轨迹缺字段时，保留未知状态。
        kept.pop("latest_sample_at", None)
        items = data.get("items")
        if isinstance(items, list) and items and isinstance(items[0], dict):
            kept["items"] = items[:1]
            kept["latest_sample_at"] = items[0].get("latest_sample_at")
            kept["has_more"] = bool(data.get("has_more")) or len(items) > 1
    if is_kb:
        _compact_kb(payload, kb_hits, kept, keep_excerpt=keep_excerpt)
    if is_log_detail:
        _compact_logs(payload, log_rows, kept, keep_excerpt=keep_excerpt)
    if is_log_summary:
        # 日志总数的摘要编号仍有效。其余行级编号只留下还能看见原文的首条关键日志。
        critical = kept.get("first_critical") or {}
        ref = critical.get("evidence_id")
        payload["evidence_ids"] = [ref] if ref else []
        if "total" in kept:
            payload["summary"] = f"指定窗口共 {kept['total']} 条匹配日志。"
    if kept == data and previous_refs == (payload.get("evidence_id"), payload.get("evidence_ids")):
        return message

    payload["data"] = kept
    payload["truncated"] = True
    return {**message, "content": tool_content(payload)}


def _compact_logs(payload: dict, rows: list, kept: dict, *, keep_excerpt: bool) -> None:
    if keep_excerpt and rows:
        # 复制首条日志后再截正文，原始工具返回仍留在 trace 里供调试看。
        row = dict(rows[0])
        row["message_truncated"] = row["message_truncated"] or len(row["message"]) > 240
        row["message"] = row["message"][:240]
        kept["logs"] = [row]
        if kept.get("returned_count", 1) > 1:
            kept["has_more"] = True
        kept["returned_count"] = 1
        payload["evidence_ids"] = [row["evidence_id"]]
        payload["summary"] = "因预算仅展示首条可引用的日志短摘。"
        return
    if str(payload.get("evidence_id", "")).startswith("logrow:"):
        payload.pop("evidence_id", None)
    payload.pop("evidence_ids", None)
    payload["summary"] = "日志正文已省略。请按更窄的窗口重查。"


def _compact_kb(payload: dict, hits: list, kept: dict, *, keep_excerpt: bool) -> None:
    if keep_excerpt and hits and isinstance(hits[0], dict):
        first = hits[0]
        evidence_id = first.get("evidence_id")
        text = first.get("text")
        if evidence_id and text:
            excerpt = {"evidence_id": evidence_id, "text": text[:240]}
            for key in ("title", "heading_path", "source"):
                excerpt[key] = first.get(key, "")
            kept["hits"] = [excerpt]
            payload["evidence_id"] = evidence_id
            payload["evidence_ids"] = [evidence_id]
            payload["summary"] = "因预算仅保留排名第一的片段，请以可见原文为准。"
            return
    # 知识库编号引用的是正文。正文全部省略时，两处可引用编号也要一起去掉。
    payload.pop("evidence_id", None)
    payload.pop("evidence_ids", None)
    payload["summary"] = "知识库正文已省略。需要引用时请缩小查询重查。"
