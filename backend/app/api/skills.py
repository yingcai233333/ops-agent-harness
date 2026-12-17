"""用户明确选择的只读运维任务。"""

from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from app.core.auth import AuthError, resolve
from app.store.session import run_db
from app.tools import registry

router = APIRouter(prefix="/skills", tags=["skills"])


class MetricRankRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    cluster: str = Field(min_length=1, max_length=64)
    metric: str = Field(min_length=1, max_length=64)
    minutes: int = Field(default=60, ge=5, le=120, strict=True)


class RankingRow(BaseModel):
    entity: str
    max: float
    min: float


class MetricRankResponse(BaseModel):
    status: Literal["ok", "no_data"]
    message: str
    cluster: str
    metric: str
    minutes: int
    window_start: datetime
    window_end: datetime
    latest_sample_at: datetime | None
    ranking: list[RankingRow] = Field(default_factory=list)
    evidence_id: str | None = None


@router.post("/metric-rank", response_model=MetricRankResponse)
async def metric_rank(
    req: MetricRankRequest,
    x_api_key: str = Header(default=""),
) -> MetricRankResponse:
    try:
        auth = await run_db(lambda: resolve(x_api_key))
    except AuthError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from None

    ctx = auth.tool_context()
    if req.cluster not in ctx.allowed_clusters:
        raise HTTPException(status_code=403, detail="无权访问该集群")

    args = req.model_dump()
    args.update({"entity_type": "ROLE", "top_k": 5, "order": "desc"})
    result = await registry.dispatch("cm_metric_rank", args, ctx)

    if result.get("reason") == "no_data":
        return MetricRankResponse(
            status="no_data",
            message=result["message"],
            **result["data"],
        )
    if result.get("code") == "TOOL_TIMEOUT":
        raise HTTPException(status_code=504, detail="指标查询超时")
    if result.get("code") in {"FORBIDDEN", "TOOL_FORBIDDEN"}:
        raise HTTPException(status_code=403, detail="无权访问该集群")
    if "code" in result or result.get("truncated"):
        raise HTTPException(status_code=502, detail="暂时无法查询指标排名")

    return MetricRankResponse(
        status="ok",
        message=result["summary"],
        evidence_id=result["evidence_id"],
        **result["data"],
    )
