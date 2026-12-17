"""核对可明确识别的正文断言。仅使用本次引用的事实，不能证明自由文本的完整语义。"""

from __future__ import annotations

import re
from collections.abc import Iterator
from decimal import Decimal

from app.agent.metric_evidence import (
    OBSERVATION_TOOLS,
    MetricObservation,
    observations_for,
    ranked_points,
)
from app.infra import YARN

# “峰值为 2050 MB”属于确定值。其它含义的数值，例如建议的阈值，不按峰值解释。
_READING = re.compile(
    r"(峰值|最高值|最大值|(?<![a-z_])peak|最后样本|末次样本|最后采样值|last_sample)"
    r"\s*(?:达到了|达到|达|为|是|约为|约|[:：=])?\s*([+-]?\d+(?:\.\d+)?)\s*(MB|GB|TB|KB|ms|%)?",
    re.I,
)
_SERVER = re.compile(
    r"(?<![\w-])(?:hbase-)?(?:REGIONSERVER|RS)-(\d+)(?![\da-z_-])", re.I | re.ASCII
)
_DATANODE = re.compile(r"(?<![\w-])(?:hdfs-)?(?:DATANODE|DN)-(\d+)(?![\w-])", re.ASCII | re.I)
# 英文单词边界要允许中文紧挨队列名，但不能把 root.etl2 认成 root.etl。
_QUEUE_NAME = r"[a-z_][\w-]*(?:\.[\w-]+)*"
_QUEUE_TOKEN = re.compile(rf"(?<![\w.-]){_QUEUE_NAME}(?![\w-]|\.[\w-])", re.ASCII | re.I)
# “YARN 队列 batch.bad”中的“队列”同时贴着两个词，要分别看前后两侧。
_QUEUE_PREFIX = re.compile(
    rf"(?:队列(?:名)?|(?<![\w.-])queue\b)\s*[:=：]?\s*[\x60'\"]?({_QUEUE_NAME})", re.ASCII | re.I
)
_QUEUE_SUFFIX = re.compile(
    rf"(?<![\w.-])({_QUEUE_NAME})[\x60'\"]?\s*(?:队列|\bqueue\b)", re.ASCII | re.I
)
_QUEUE_SUBJECT = re.compile(
    rf"^\s*[\x60'\"]?({_QUEUE_NAME})[\x60'\"]?\s*的?\s*(?:峰值|最高值|最大值|末次样本|最后样本|peak\b)",
    re.ASCII | re.I,
)
_NON_QUEUE_WORDS = {"yarn", "impala", "hdfs", "hbase", "hive", "yarn_pending_mb", "mb", "gb", "rpc"}
_VERSION = re.compile(r"v\d+(?:\.\d+)+")
# 时间提示按出现顺序处理。逗号可以延续峰值语境，明确换时间则停止沿用。
_TIME_CUE = re.compile(
    r"(?P<peak>(?:峰值|最高值|最大值)的?(?:时刻?|处)|同一时刻|同时|此时|当时|该时刻|at_peak)"
    r"|之后|以后|过后|(?<=时刻)后|(?<=峰值)后|随后|稍后|后续|后来|全窗|独立|另外|另查|另一时刻|末次样本|最后样本|最后采样值"
    r"|(?:[零一二三四五六七八九十几\d.]{1,12}\s*(?:秒|分钟|小时)|\d{1,2}:\d{2})\s*后",
    re.I,
)
_RELATED = {
    "hdfs_ack_rtt_ms": r"ACK(?:\s*RTT)?\s*(?:往返)?(?:耗时|时延|延迟)?",
    "hdfs_read_block_avg_ms": r"读块(?:平均)?(?:耗时|时延|延迟)?",
    "yarn_available_mb": r"可用内存",
    "yarn_allocated_mb": r"已分配内存",
    "yarn_pending_containers": r"待分配容器(?:数)?",
    "yarn_apps_pending": r"等待应用(?:数)?",
}
_RELATED_READINGS = {}
for _metric, _alias in _RELATED.items():
    _RELATED_READINGS[_metric] = re.compile(
        rf"(?:{_metric}|{_alias})\s*(?:达到了|达到|达|仅为|为|是|约为|约|[:：=])?\s*"
        r"([+-]?\d+(?:\.\d+)?)\s*(MB|GB|TB|KB|ms|s|%)?",
        re.I,
    )
_MEMORY = re.compile(r"(?<![\d.])([+-]?\d+(?:\.\d+)?)\s*MB(?![a-zA-Z/])", re.I)
_NORMAL = (
    r"\s*的?(?:健康状态|健康度|状态)?\s*(?:为|是|[:：=])?\s*"
    r"(?:正常|健康(?=$|[\s，。；,.])|GOOD\b|没有异常|未出现异常|无异常)"
)
_ALL_GOOD = re.compile(r"(?:所有|全部|各个)服务(?:均|都|全部)?" + _NORMAL, re.I)


def _reversed_health(text: str, data: dict) -> bool:
    services = list(data.get("services") or [])
    if data.get("service"):
        services.append(data["service"])
    for service in services:
        if not isinstance(service, dict):
            continue
        if service.get("health") not in ("BAD", "CONCERNING"):
            continue
        name = service.get("service", "")
        if _ALL_GOOD.search(text) or (name and re.search(re.escape(name) + _NORMAL, text, re.I)):
            return True
    for role in data.get("unhealthy_roles") or data.get("roles") or []:
        if not isinstance(role, dict):
            continue
        name = role.get("role")
        if name and role.get("health") in ("BAD", "CONCERNING"):
            if re.search(re.escape(name) + _NORMAL, text, re.I):
                return True
    return False


def _queue_names(clause: str, facts: list[MetricObservation]) -> set[str]:
    """文件、配置键和版本也有点号。未知名称需要队列标签或直接充当读数的主语。"""
    known = {fact.entity.casefold() for fact in facts if fact.entity_type == "QUEUE"}
    names = set()
    for token in _QUEUE_TOKEN.finditer(clause):
        word = token[0].casefold()
        if word in known or word.startswith("root."):
            names.add(word)
    if not known:
        return names

    for name in _QUEUE_PREFIX.findall(clause):
        names.add(name.casefold())
    for match in _QUEUE_SUFFIX.finditer(clause):
        name = match[1].casefold()
        # “YARN-1 队列 root.etl”左侧是服务标识，右侧才是队列。
        # 只处理这个有明确队列名的组合，保留未知队列与错服务的拒绝路径。
        if name == YARN.service.casefold() and name not in known:
            tail = clause[match.end(1) :].lstrip()
            if _QUEUE_PREFIX.match(tail):
                continue
        names.add(name)
    # “batch.bad 峰值为…”没有标签，也不能借用已引用的 root.etl。
    subject = _QUEUE_SUBJECT.match(clause)
    if subject and "." in subject[1]:
        names.add(subject[1].casefold())

    queues = set()
    for name in names:
        if name not in known:
            if name in _NON_QUEUE_WORDS or _VERSION.fullmatch(name):
                continue
            if name.endswith((".xml", ".json", ".log")) or name.startswith("yarn.scheduler."):
                continue
        queues.add(name)
    return queues


def _targets(clause: str, facts: list[MetricObservation]) -> list[MetricObservation] | None:
    """None 表示没有点名，空列表表示点了名但无匹配证据，不能退回其它对象。"""
    for pattern in (_DATANODE, _SERVER):
        numbers = {value.lstrip("0") or "0" for value in pattern.findall(clause)}
        if not numbers:
            continue
        if len(numbers) != 1:
            return []
        matching = []
        for fact in facts:
            found = pattern.fullmatch(fact.entity)
            if found and (found[1].lstrip("0") or "0") in numbers:
                matching.append(fact)
        return matching
    queues = _queue_names(clause, facts)
    if queues:
        if len(queues) != 1:
            return []
        return [
            fact
            for fact in facts
            if fact.entity_type == "QUEUE" and fact.entity.casefold() in queues
        ]
    named = [
        fact
        for fact in facts
        if fact.entity_type != "QUEUE" and fact.entity.casefold() in clause.casefold()
    ]
    return named or None


def _clauses(
    text: str, facts: list[MetricObservation]
) -> Iterator[tuple[str, list[MetricObservation], list[str]]]:
    """跨逗号沿用对象和时刻，但不跨句或跨结论字段。主读数仍按完整子句校验。"""
    for sentence in re.split(r"[。；;！？!?\r\n]+|\.(?=\s|$)", text):
        targets = facts
        at_peak = False
        for clause in re.split(r"[，,]", sentence):
            named = _targets(clause, facts)
            if named is not None:
                targets = named

            # 一段内也可能先报峰值时刻的读数，再说“五分钟后”。保留切换前的部分。
            spans = []
            start = 0
            for cue in _TIME_CUE.finditer(clause):
                if at_peak:
                    spans.append(clause[start : cue.start()])
                at_peak = cue.lastgroup == "peak"
                start = cue.end()
            if at_peak:
                spans.append(clause[start:])
            yield clause, targets, spans


def _related_conflict(clause: str, candidates: list, rows: dict) -> bool:
    for metric, pattern in _RELATED_READINGS.items():
        for reading in pattern.finditer(clause):
            values = []
            for fact in candidates:
                same_time = rows.get(fact, {})
                if metric in same_time:
                    values.append(same_time[metric])
            if not values or any(value is None for value in values):
                return True
            if reading[2] and not metric.endswith("_" + reading[2].lower()):
                return True
            if any(Decimal(str(value)) != Decimal(reading[1]) for value in values):
                return True
    return False


def conflicts(final: dict, trace: list[dict]) -> list[str]:
    """运行时传可见快照，评测时也可对外部录入的报告单独复查。"""
    citations = final.get("evidence") or []
    parts = [str(final.get(key, "")) for key in ("root_cause", "reasoning")]
    parts.extend(str(action) for action in final.get("actions") or [])
    text = "\n".join(parts)
    # 同一版既有峰值又有末次样本。只选明细实际声明的种类，原值仍从工具拿。
    selected = set()
    for row in final.get("metric_observations") or []:
        if (
            isinstance(row, dict)
            and isinstance(row.get("evidence_id"), str)
            and isinstance(row.get("kind"), str)
        ):
            selected.add((row["evidence_id"], row["kind"], row.get("entity"), row.get("metric")))
    facts = []
    related = {}
    for call in trace:
        result = call.get("result") or {}
        if not isinstance(result, dict) or not isinstance(result.get("data") or {}, dict):
            continue
        if (
            "code" in result
            or not result.get("evidence_id")
            or result["evidence_id"] not in citations
        ):
            continue
        if call.get("tool") in ("cm_cluster_health", "cm_service_status"):
            if _reversed_health(text, result.get("data") or {}):
                return ["正文将证据中异常的服务或角色写为正常，请按本次健康快照更正"]
        if call.get("tool") in OBSERVATION_TOOLS:
            if result["evidence_id"].startswith("infra:"):
                for fact, row in ranked_points(result):
                    related[fact] = row.get("at_peak") or {}
            for fact in observations_for(result):
                # 一份排名可以列多台机器，没写进明细的同行不能给正文背书。
                if (fact.evidence_id, fact.kind, fact.entity, fact.metric) in selected:
                    facts.append(fact)
    if not facts:
        return []

    for clause, candidates, peak_spans in _clauses(text, facts):
        for span in peak_spans:
            if _related_conflict(span, candidates, related):
                return ["正文同一时刻的伴随读数与所引峰值行不符，请保留服务端显示的原始读数"]
        if not candidates and _READING.search(clause):
            return ["正文对象与所引指标明细不符，请分别核对节点或队列全名"]
        named_metrics = [fact for fact in candidates if fact.metric.lower() in clause.lower()]
        if "写块" in clause and not named_metrics:
            named_metrics = [
                fact for fact in candidates if fact.metric == "hdfs_write_block_avg_ms"
            ]
        for metric, alias in _RELATED.items():
            if re.search(
                alias + r"\s*的?\s*(?:全窗(?:口)?)?\s*(?:峰值|最高值|最大值)", clause, re.I
            ):
                named_metrics = [fact for fact in candidates if fact.metric == metric]
                if not named_metrics and _READING.search(clause):
                    return ["正文中的独立峰值缺少对应指标的观测"]
        candidates = named_metrics or candidates
        for match in _READING.finditer(clause):
            label, value, unit = match.groups()
            last = label.lower() in {"最后样本", "末次样本", "最后采样值", "last_sample"}
            kind = "last_sample" if last else "peak"
            title = "末次样本" if last else "峰值"
            readings = [fact for fact in candidates if fact.kind == kind]
            if not readings:
                return [f"正文{title}没有对应的指标明细，请补充同一观测的明细或删除正文读数"]
            if unit:
                # 有明确单位的峰值只接受原单位，避免把 100 MB 写成 100 GB。
                readings = [
                    fact for fact in readings if fact.metric.lower().endswith("_" + unit.lower())
                ]
                if not readings:
                    return [f"正文{title}单位与所引时序证据不符，请使用指标原单位"]
            values = {Decimal(str(item.value)) for item in readings}
            if len(values) > 1:
                return [f"正文{title}可能指向多份不同观测，请分清节点或只在指标明细中列出原值"]
            if Decimal(value) not in values:
                return [f"正文{title}与所引时序证据不符，请只在指标明细中列出原值"]
        # 只核实明确的内存读数，避免把其它业务中同单位的配置项误当观测值。
        if re.search(r"memstore|堆内存|内存占用", clause, re.I) and not re.search(
            r"建议|阈值|配置", clause
        ):
            memory = [fact for fact in candidates if fact.metric.lower().endswith("_mb")]
            for match in _MEMORY.finditer(clause):
                if memory and not any(
                    Decimal(match[1]) == Decimal(str(item.value)) for item in memory
                ):
                    return ["正文内存读数与所引时序证据不符，请只在指标明细中列出原值"]
    return []
