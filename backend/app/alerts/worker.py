"""与浏览器连接分离的告警消费与执行。"""

import logging

from app.agent import loop
from app.alerts import notify, policy, source, store
from app.core.auth import AuthContext
from app.core.config import Settings
from app.store import chat_store
from app.store.session import run_db

logger = logging.getLogger(__name__)


def summarize(result: loop.RunResult, evidence_source: str) -> tuple[str, dict]:
    # 单独记录必查项是否拿到数据。比如模型给出了有据结论，缺少日志时仍显示需补查。
    checks = {name: {"state": "not_run"} for name in ("metric", "logs")}
    detail = {}
    for step in result.trace:
        payload = step["result"]
        data = payload.get("data") or {}
        if step["tool"] == "cm_tsquery" and step["args"].get("metric") == policy.METRIC:
            slot = "metric"
        elif step["tool"] == "log_summary" and not str(step["args"].get("level") or "").strip():
            slot = "logs"
        elif step["tool"] == "query_logs" and "code" not in payload:
            for row in data.get("logs") or []:
                detail[row["evidence_id"]] = row
            continue
        else:
            continue
        if "code" in payload:
            if checks[slot]["state"] not in {"ok", "lagging"}:
                state = "missing" if payload.get("reason") == "no_data" else "error"
                checks[slot] = {"state": state, "code": payload["code"]}
        elif slot == "metric":
            checks[slot] = {
                "state": "lagging" if data["sampling"]["status"] == "lagging" else "ok",
                "evidence_id": payload["evidence_id"],
                "summary": payload["summary"],
                "peak": data["peak"],
                "peak_at": data["peak_at"],
                "latest_sample_at": data["latest_sample_at"],
            }
        else:
            checks[slot] = {
                "state": "ok",
                "evidence_id": payload["evidence_id"],
                "summary": payload["summary"],
                "total": data["total"],
                "first_critical": data["first_critical"],
            }
    first = checks["logs"].get("first_critical")
    checks["log_detail"] = {"state": "not_required"}
    if first:
        row = detail.get(first["evidence_id"])
        if row is not None:
            checks["log_detail"] = {"state": "ok", "sample": row}
        else:
            checks["log_detail"] = {"state": "not_verified", "evidence_id": first["evidence_id"]}
    complete = result.ok and all(
        check["state"] in {"ok", "not_required"} for check in checks.values()
    )
    status = "reported" if complete else "needs_review"
    return status, {
        "checks": checks,
        "evidence_source": evidence_source,
        "reason": result.reason or "ok",
        "model_steps": result.steps,
        "latency_ms": result.latency_ms,
        "prompt_tokens": result.prompt_tokens,
        "completion_tokens": result.completion_tokens,
    }


async def process_next(
    auth: AuthContext, settings: Settings, gateway: loop.ModelGateway, webhooks: dict[str, str]
) -> str | None:
    clusters = policy.permitted_clusters(auth, settings)
    if not clusters:
        return None
    job = await run_db(lambda: store.claim(clusters, settings))
    if job is None:
        return None
    question = policy.question_for(job)
    ctx = auth.tool_context(scope=policy.scope_for(job))
    ctx.allowed_clusters = {job.cluster}
    ctx.evidence_source = job.evidence_source
    try:
        result = await loop.run(
            question, ctx=ctx, clusters=[job.cluster], gateway=gateway, max_steps=8
        )
        status, report = summarize(result, job.evidence_source)
    except Exception as exc:
        logger.warning("告警诊断暂不可用 (%s)", type(exc).__name__)
        result = loop.RunResult(reason="diagnosis_unavailable")
        status, report = "failed", {"reason": result.reason}
    if (
        result.reason in {"diagnosis_unavailable", "model_unavailable", "run_timeout"}
        and not result.trace
    ):
        if job.attempts < settings.alert_max_attempts:
            saved = await run_db(lambda: store.finish(job, status="queued", report=report))
            return "retry_scheduled" if saved else "lease_lost"
        status = "failed"
    webhook = webhooks.get(job.cluster, "")
    saved = await run_db(
        lambda: store.finish(
            job,
            status=status,
            report=report,
            question=question,
            final=result.final,
            meta=chat_store.turn_metadata(result),
            notify=bool(webhook),
        )
    )
    if not saved:
        return "lease_lost"
    # 提交和提醒分开，值班人打开链接时数据库里已经有报告。
    if webhook:
        delivery = await notify.send(webhook, settings.alert_ui_url, job.id)
        await run_db(lambda: store.mark_notified(job.id, delivery))
    return status


async def poll(auth: AuthContext, settings: Settings, fixture=None) -> dict:
    # 先检查全量授权再读水位。少一台集群时读走这批数据会导致其告警被永久跳过。
    clusters = policy.worker_clusters(auth, settings)
    after = await run_db(lambda: store.cursor_for(settings))
    rows = await run_db(lambda: source.read_page(after, settings.alert_batch_size, fixture))
    evidence_source = (
        "fixture"
        if fixture is not None
        else "starrocks_all"
        if settings.starrocks_metrics
        else "starrocks"
    )
    return await run_db(lambda: store.accept_page(rows, after, clusters, settings, evidence_source))
