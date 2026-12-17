# -*- coding: utf-8 -*-
"""会话与消息的读写。

消息按 ID 追加和回放，会话记录维护归属、标题和更新时间。
Agent 返回后，save_turn 用一个事务提交会话记录和一轮问答。
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.store.models import Conversation, Message, TurnRequest
from app.store.session import session_scope

TITLE_MAX = 60


def _new_id() -> str:
    return uuid.uuid4().hex


class ConversationForbidden(Exception):
    """会话不属于当前用户。读写都要拦，否则就是 IDOR。"""


def _stage_conversation(db: Session, conversation_id: str, user_id: str, title: str) -> str:
    """核对现有会话的归属，准备更新或创建。"""
    uid = user_id or "local"
    if conversation_id:
        row = db.get(Conversation, conversation_id, with_for_update=True)
        if row is not None:
            if row.user_id != uid:
                raise ConversationForbidden("无权写入会话 " + conversation_id[:8])
            row.updated_at = datetime.now()
            return row.id
    cid = conversation_id or _new_id()
    db.add(
        Conversation(
            id=cid,
            user_id=uid,
            title=(title or "")[:TITLE_MAX],
        )
    )
    return cid


def ensure_conversation(conversation_id: str, user_id: str, title: str) -> str:
    """单独保存会话记录。传空 ID 时新建。"""
    with session_scope() as db:
        return _stage_conversation(db, conversation_id, user_id, title)


def _stage_message(
    db: Session, conversation_id: str, role: str, content: str, meta: dict | None = None
) -> Message:
    msg = Message(
        conversation_id=conversation_id,
        role=role,
        content=content or "",
        meta=json.dumps(meta or {}, ensure_ascii=False, default=str),
    )
    db.add(msg)
    return msg


def append_message(conversation_id: str, role: str, content: str, meta: dict | None = None) -> int:
    with session_scope() as db:
        msg = _stage_message(db, conversation_id, role, content, meta)
        db.flush()
        return int(msg.id)


def conclusion_to_text(final: dict | None) -> str:
    """把结论 JSON 渲染成可读文本，给消息列表用。

    存结构化 JSON 也行，但列表页要直接显示，所以落一份文本。
    """
    if not final:
        return ""
    reply = final.get("reply")
    if final.get("kind") == "chat" and isinstance(reply, str):
        return reply
    parts = []
    for item in final.get("metric_observations") or []:
        label = "窗口峰值" if item["kind"] == "peak" else "窗口最后样本"
        parts.append(
            f"指标观测：{item['cluster']} / {item['entity_type']} / {item['entity']} / {item['metric']}，"
            f"{label} {item['value']}，采样 {item['observed_at']}，"
            f"窗口 {item['window_start']} 至 {item['window_end']}。"
        )
        for metric, value in (item.get("at_peak") or {}).items():
            reading = "缺样" if value is None else str(value)
            parts.append(f"同一时刻 {metric} {reading}。")
        if item.get("quality_warning"):
            parts.append(item["quality_warning"])
        sampling = item.get("sampling") or {}
        if sampling.get("status") == "lagging":
            parts.append(f"采样滞后：窗口内最后采样 {sampling['latest_sample_at']}。")
    for item in final.get("metric_no_data") or []:
        target = "全部对象" if item["entity"] == "*" else item["entity"]
        parts.append(
            f"缺少样本：{item['cluster']} / {item['entity_type']} / {target} / {item['metric']}，"
            f"窗口 {item['window_start']} 至 {item['window_end']}。"
        )
    title = "诊断判断" if parts else "根因"
    for key, label in (("root_cause", title), ("reasoning", "推理")):
        val = str(final.get(key) or "").strip()
        if val:
            parts.append(label + "：" + val)
    actions = [str(a).strip() for a in (final.get("actions") or []) if str(a).strip()]
    if actions:
        parts.append("处置建议：")
        parts.extend("  " + str(i) + ". " + a for i, a in enumerate(actions, start=1))
    return "\n".join(parts)


def save_turn(
    conversation_id: str, user_id: str, question: str, final: dict | None, meta: dict | None = None
) -> str:
    """提交一轮问答和会话更新后，返回会话 ID。"""
    with session_scope() as db:
        return stage_turn(db, conversation_id, user_id, question, final, meta)


def stage_turn(
    db: Session,
    conversation_id: str,
    user_id: str,
    question: str,
    final: dict | None,
    meta: dict | None,
) -> str:
    cid = _stage_conversation(db, conversation_id, user_id, question)
    db.flush()
    _stage_message(db, cid, "user", question)
    _stage_message(db, cid, "assistant", conclusion_to_text(final), meta)
    return cid


def turn_metadata(result) -> dict:
    # 回放使用结论和有界工具摘要。完整数据库出参仍留在执行轨迹里。
    steps = []
    for item in result.trace:
        reply = item.get("result") or {}
        steps.append(
            {
                "tool": item.get("tool"),
                "args": item.get("args") or {},
                "ok": "code" not in reply,
                "summary": str(reply.get("summary") or reply.get("message") or "")[:200],
                "evidenceId": str(reply.get("evidence_id") or ""),
                # 只给回放增加调用元信息，不保存完整响应、模型消息或推理内容。
                "callId": str(item.get("call_id") or "")[:128],
                "execution": str(item.get("execution") or "")[:32],
                "latencyMs": item.get("latency_ms"),
            }
        )
    return {
        "steps": result.steps,
        "reason": result.reason,
        "tools": [step["tool"] for step in steps],
        "final": result.final,
        "step_records": steps,
        "evidence": (result.final or {}).get("evidence") or [],
        "prompt_tokens": result.prompt_tokens,
        "completion_tokens": result.completion_tokens,
        "latency_ms": result.latency_ms,
        "problems": result.problems[:3],
    }


@dataclass(frozen=True)
class Claim:
    key: str
    attempt: str
    status: str
    response: dict | None = None


def _utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def claim_turn(
    user_id: str,
    request_id: str,
    payload: str,
    lease_seconds: float,
    *,
    legacy_payload: str | None = None,
) -> Claim:
    # key 找到同一用户的同一请求，fingerprint 比较请求内容，attempt 标记这一次执行者。
    # 若执行者超时退出，重试可以接手同一行，同时换成新的 attempt。
    key = hashlib.sha256((user_id + "\0" + request_id).encode("utf-8")).hexdigest()
    fingerprint = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    # 两种序列化对应同一个请求。新增记录仍使用当前指纹，读取时兼容旧记录。
    fingerprints = {fingerprint}
    if legacy_payload is not None:
        fingerprints.add(hashlib.sha256(legacy_payload.encode("utf-8")).hexdigest())
    attempt = _new_id()
    now = _utc_now()
    until = now + timedelta(seconds=lease_seconds)
    try:
        with session_scope() as db:
            db.add(
                TurnRequest(key=key, fingerprint=fingerprint, attempt=attempt, lease_until=until)
            )
        return Claim(key, attempt, "claimed")
    except IntegrityError:
        with session_scope() as db:
            # 只有同内容、尚未完成、租约到期的请求可以接手。条件和更新放在同一条 SQL 中。
            changed = db.execute(
                update(TurnRequest)
                .where(
                    TurnRequest.key == key,
                    TurnRequest.fingerprint.in_(fingerprints),
                    TurnRequest.response.is_(None),
                    TurnRequest.lease_until <= now,
                )
                .values(attempt=attempt, lease_until=until)
            )
            if changed.rowcount == 1:
                return Claim(key, attempt, "claimed")
            row = db.get(TurnRequest, key)
            if row is None:
                raise
            if row.fingerprint not in fingerprints:
                return Claim(key, "", "conflict")
            if row.response is not None:
                return Claim(key, "", "replayed", json.loads(row.response))
            return Claim(key, "", "busy")


def _active_claim(claim: Claim):
    # 三个条件合起来确认当前执行者仍拥有这行，且结果尚未保存。
    return (
        TurnRequest.key == claim.key,
        TurnRequest.attempt == claim.attempt,
        TurnRequest.response.is_(None),
    )


def release_turn(claim: Claim) -> None:
    with session_scope() as db:
        db.execute(update(TurnRequest).where(*_active_claim(claim)).values(lease_until=_utc_now()))


def complete_turn(
    claim: Claim, conversation_id: str, user_id: str, question: str, meta: dict, response: dict
) -> dict:
    with session_scope() as db:
        # 先锁住租约行，接手或取消后旧 worker 不能再提交消息。
        changed = db.execute(
            update(TurnRequest)
            .where(*_active_claim(claim), TurnRequest.lease_until > _utc_now())
            .values(lease_until=_utc_now())
        )
        if changed.rowcount != 1:
            raise RuntimeError("请求租约已结束")
        cid = stage_turn(db, conversation_id, user_id, question, response["final"], meta)
        # 会话、两条消息和可回放的响应共用这一次提交。
        saved = {**response, "conversation_id": cid, "saved": True}
        record = db.get(TurnRequest, claim.key)
        record.response = json.dumps(saved, ensure_ascii=False)
        return saved


def to_llm_history(messages: list[dict], max_messages: int = 6, max_chars: int = 800) -> list[dict]:
    """把落库的消息转成能喂给模型的历史。

    只保留 user / assistant 两类：工具调用和结果没法「重放」——
    那需要 tool_call_id 一一对应，而落库时并没有存完整配对，
    硬拼会让 API 直接报 400。所以历史只给模型的「人话」部分。
    """
    out: list[dict] = []
    for m in messages[-max_messages:]:
        role = m.get("role")
        if role not in ("user", "assistant"):
            continue
        content = str(m.get("content") or "").strip()
        if role == "assistant" and not content:
            meta = m.get("meta") or {}
            final = meta.get("final")
            if isinstance(final, dict):
                content = conclusion_to_text(final).strip()
        if not content:
            continue
        out.append({"role": role, "content": content[:max_chars]})
    return out


def load_messages(
    conversation_id: str,
    limit: int = 100,
    user_id: str | None = None,
    *,
    recent: bool = False,
    before: int | None = None,
) -> list[dict]:
    """读会话消息。

    user_id 不为空时校验归属：不属于该用户就返回空列表，
    让上层回 404 —— 不要回 403，那等于告诉对方「这个 id 是存在的」。
    """
    with session_scope() as s:
        if user_id is not None:
            owner = s.get(Conversation, conversation_id)
            if owner is None or owner.user_id != (user_id or "local"):
                return []
        order = Message.id.desc() if recent else Message.id.asc()
        stmt = select(Message).where(Message.conversation_id == conversation_id)
        if before is not None:
            # 下一页只取比上一页最早消息还早的行，上一页的边界行不会重复返回。
            stmt = stmt.where(Message.id < before)
        rows = list(s.scalars(stmt.order_by(order).limit(limit)))
        if recent:
            rows.reverse()
        return [
            {
                "id": m.id,
                "role": m.role,
                "content": m.content,
                "meta": json.loads(m.meta) if m.meta else {},
                "created_at": m.created_at.isoformat(timespec="seconds"),
            }
            for m in rows
        ]


def conversation_page(
    user_id: str | None, limit: int, before: tuple[datetime, str] | None = None
) -> dict:
    with session_scope() as s:
        stmt = select(Conversation)
        if user_id:
            stmt = stmt.where(Conversation.user_id == user_id)
        if before is not None:
            updated_at, cid = before
            # 会话按更新时间倒序。两条会话同一时间时，用 ID 决定先后，避免翻页漏项。
            stmt = stmt.where(
                or_(
                    Conversation.updated_at < updated_at,
                    and_(Conversation.updated_at == updated_at, Conversation.id < cid),
                )
            )
        # 多读一行判断还有没有下一页，游标仍取当前页实际返回的最后一行。
        stmt = stmt.order_by(Conversation.updated_at.desc(), Conversation.id.desc()).limit(
            limit + 1
        )
        rows = list(s.scalars(stmt))
        items = [
            {
                "id": c.id,
                "user_id": c.user_id,
                "title": c.title,
                "updated_at": c.updated_at.isoformat(timespec="seconds"),
            }
            for c in rows[:limit]
        ]
        next_cursor = None
        if len(rows) > limit:
            last = rows[limit - 1]
            next_cursor = last.updated_at.isoformat() + "|" + last.id
        return {"items": items, "next_cursor": next_cursor}


def list_conversations(user_id: str | None = None, limit: int = 20) -> list[dict]:
    return conversation_page(user_id, limit)["items"]
