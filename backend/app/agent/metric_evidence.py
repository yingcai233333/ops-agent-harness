"""把一条时序指标观测绑定到模型看过的同一次工具返回。"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError

from app.infra import PROFILES


class MetricScope(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    cluster: str
    entity_type: str
    entity: str
    metric: str
    window_start: str
    window_end: str


class MetricObservation(MetricScope):
    model_config = ConfigDict(allow_inf_nan=False)

    evidence_id: str
    kind: Literal["peak", "last_sample"]
    observed_at: str
    value: float


OBSERVATIONS = TypeAdapter(list[MetricObservation])
OBSERVATION_TOOLS = frozenset({"cm_tsquery", *PROFILES})


def _results(trace: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    for item in trace:
        result = item.get("result")
        if item.get("tool") in OBSERVATION_TOOLS and isinstance(result, dict):
            yield result


def _scope(data: dict[str, Any]) -> MetricScope | None:
    # 按 MetricScope 的字段名从工具返回逐项取值，任何必需字段缺失就不能确定观测范围。
    fields = {field: data.get(field) for field in MetricScope.model_fields}
    if all(isinstance(value, str) and value for value in fields.values()):
        return MetricScope.model_validate(fields)
    return None


def ranked_points(result: dict[str, Any]) -> Iterator[tuple[MetricObservation, dict]]:
    """让主指标及同一行的读数一起走，不能靠名次或数值重新拼接。"""
    data = result.get("data") or {}
    for row in data.get("items") or []:
        if not isinstance(row, dict):
            continue
        scope = _scope({**data, "entity": row.get("entity")})
        if scope is None or "peak" not in row or "peak_at" not in row:
            continue
        try:
            fact = MetricObservation(
                **scope.model_dump(),
                evidence_id=result.get("evidence_id"),
                kind="peak",
                value=row["peak"],
                observed_at=row["peak_at"],
            )
        except ValidationError:
            # 旧轨迹缺失关键字段时，不能把残缺的读数变成可引用的证据。
            continue
        yield fact, row


def observations_for(result: dict[str, Any]) -> Iterator[MetricObservation]:
    """时序查询有峰值和末次值。基础设施排名只有每个可见对象的主指标峰值。"""
    data = result.get("data") or {}
    if str(result.get("evidence_id", "")).startswith("infra:"):
        for fact, _ in ranked_points(result):
            yield fact
        return
    scope = _scope(data)
    if scope is None:
        return
    # 一次查询允许引用两种事实。峰值对应 peak_at，窗口内最后一个采样点对应 latest_sample_at。
    for kind, value_key, time_key in (
        ("peak", "peak", "peak_at"),
        ("last_sample", "last", "latest_sample_at"),
    ):
        if value_key in data and time_key in data:
            yield MetricObservation(
                **scope.model_dump(),
                evidence_id=result["evidence_id"],
                kind=kind,
                value=data[value_key],
                observed_at=data[time_key],
            )


def check(final: dict[str, Any], trace: list[dict[str, Any]]) -> list[str]:
    """校验引用的峰值或窗口最后样本。精确匹配同一次可见返回中的全部字段。"""
    try:
        claims = OBSERVATIONS.validate_python(final.get("metric_observations", []))
    except ValidationError:
        return ["metric_observations 必须是按指定格式填写的指标事实数组"]

    evidence = set(final.get("evidence", []))
    expected: dict[str, set[MetricObservation]] = {}
    for result in _results(trace):
        source = result.get("evidence_id")
        if "code" in result or not isinstance(source, str) or not source:
            continue
        if source not in evidence:
            continue
        # 兼容旧轨迹时，同号不同值无法唯一定位。不要合并两次查询的事实。
        facts = set(observations_for(result))
        if source in expected and expected[source] != facts:
            return ["同一时序证据编号对应多份不同观测，请重新查询后引用"]
        expected[source] = facts

    problems = []
    covered: set[str] = set()
    for claim in claims:
        if claim not in expected.get(claim.evidence_id, set()):
            source_name = "排名" if claim.evidence_id.startswith("infra:") else "cm_tsquery"
            problems.append(
                f"{claim.entity} 的 {claim.metric}（{claim.kind}）与所引 {source_name} 返回不符。"
                "请从同一条可见结果复制集群、对象类型、对象、指标、窗口、采样时刻、数值和证据编号。"
            )
        else:
            covered.add(claim.evidence_id)
    for source, candidates in expected.items():
        # 模型引用了时序编号时，至少给出一条对应事实，避免只列编号却省略可核验的观测。
        if not candidates:
            problems.append(f"{source} 的观测字段不可用，请缩小范围重查或移除此引用")
        elif source not in covered:
            problems.append(f"{source} 缺少对应的 metric_observations 事实")
    return problems


def empty_windows(trace: list[dict[str, Any]]) -> list[dict[str, str]]:
    """按同一对象和窗口的最近一次有效查询更新，超时和无权限不改变已有判断。"""
    windows: dict[MetricScope, None] = {}
    for result in _results(trace):
        data = result.get("data") or {}
        if result.get("reason") == "no_data":
            if "requested_entity" in data:
                # 全集群未查到该指标，不等于某个具体对象未采样。
                data = {**data, "entity": data.get("requested_entity") or "*"}
            scope = _scope(data)
            if scope is not None:
                windows[scope] = None
        elif "code" not in result and result.get("evidence_id"):
            # 榜单顶层没有 entity。只有实际可见的行才能撤销该对象的缺样记录。
            for fact in observations_for(result):
                scope = MetricScope(**fact.model_dump(include=set(MetricScope.model_fields)))
                windows.pop(scope, None)
                windows.pop(scope.model_copy(update={"entity": "*"}), None)
    return [scope.model_dump() for scope in windows]


def attach_sampling(final: dict[str, Any], trace: list[dict[str, Any]]) -> None:
    """核验后从同一条原始观测回填时效、伴随读数与质量提醒。"""
    claims = OBSERVATIONS.validate_python(final.get("metric_observations", []))
    if not claims:
        return
    sources = {}
    for result in _results(trace):
        if "code" in result or not result.get("evidence_id"):
            continue
        if str(result["evidence_id"]).startswith("infra:"):
            sources.update(ranked_points(result))
        else:
            for fact in observations_for(result):
                sources[fact] = result["data"]
    for row, claim in zip(final["metric_observations"], claims):
        source = sources.get(claim, {})
        for field in ("sampling", "at_peak"):
            if isinstance(source.get(field), dict):
                row[field] = dict(source[field])
        if source.get("quality_warning"):
            row["quality_warning"] = source["quality_warning"]
