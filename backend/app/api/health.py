# -*- coding: utf-8 -*-
"""进程探活和诊断入口的就绪探针。"""

import asyncio

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.exc import TimeoutError as PoolTimeout

from app.core.auth import configuration_status
from app.core.config import get_settings
from app.core.egress import check_origin
from app.store.models import Base, Cluster
from app.store.session import run_db, session_scope

router = APIRouter(tags=["health"])


@router.get("/health")
def health():
    s = get_settings()
    # 只报「有没有配」，绝不回显密钥本身
    return {
        "status": "ok",
        "app": s.app_name,
        "configured": {
            "llm": bool(s.llm_base_url and s.llm_api_key and s.llm_model),
            "cm": bool(s.cm_url and s.cm_user and s.cm_password),
            "mysql": s.database_url.startswith(("mysql", "mariadb")) or bool(s.mysql_dsn),
            "milvus": bool(s.milvus_uri),
        },
    }


def _check_schema() -> str:
    with session_scope() as db:
        db.execute(select(1))
        try:
            for table in Base.metadata.sorted_tables:
                db.execute(select(table).limit(0))
        except SQLAlchemyError:
            return "schema_unavailable"
        if db.scalar(select(Cluster.name).limit(1)) is None:
            return "no_clusters"
    return "ready"


async def _check_storage() -> str:
    try:
        return await run_db(_check_schema)
    except PoolTimeout:
        return "pool_busy"
    except Exception:  # 探针响应只包含故障分类。
        return "unavailable"


@router.get("/ready")
async def ready(request: Request):
    settings = get_settings()
    state = request.app.state
    probe = getattr(state, "storage_probe", None)
    if probe is None or probe.done():
        probe = asyncio.create_task(_check_storage())
        state.storage_probe = probe
    try:
        # 请求超时不应重开一条 SQL，后续探针仍共享执行中的任务。
        database = await asyncio.wait_for(asyncio.shield(probe), timeout=settings.readiness_timeout)
    except asyncio.TimeoutError:
        database = "timeout"
    auth = configuration_status(settings)
    model = bool(settings.llm_base_url.strip() and settings.llm_model.strip())
    if (
        settings.llm_context_tokens
        and settings.llm_context_tokens <= settings.llm_max_tokens + settings.llm_token_margin
    ):
        model = False
    if model and settings.shared_deployment:
        try:
            check_origin(settings.llm_base_url, settings.allowed_model_origin)
        except ValueError:
            model = False
    is_ready = database == "ready" and auth in {"local", "configured"} and model
    return JSONResponse(
        status_code=200 if is_ready else 503,
        content={
            "status": "ready" if is_ready else "not_ready",
            "checks": {
                "storage": database,
                "auth": auth,
                "model_config": "configured" if model else "missing",
            },
        },
    )
