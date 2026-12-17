# -*- coding: utf-8 -*-
"""证据护栏。

唯一职责：判断一个结论是不是「有据可依」。

先检查证据和数字的基本条件：
  1. 有没有 evidence 字段
  2. 每条 evidence 是不是本轮真的出现过（防编造编号）
  3. 结论里引用的数字，是不是能在工具返回里找到（防编造数值）
第 3 条最容易被忽略 —— 前两条都能满足，同时把 1832 说成「约 2000」。
时序指标另按结构化事实核对归属和查询范围。
"""

from __future__ import annotations

import re
from typing import Any

from app.agent import claims, metric_evidence

# 只校验两位以上整数或带小数的实数值（如 99.95、1.5）：
# 单个一位数（3 个、5 分钟、步骤 1.）太容易是虚指；
# 正则拆解：
#   (?<![\w.-])   -> 前面不能是字母/数字/下划线/点/连字符（避开 RS-12、v2.4、IP 后段）
#   \d+\.\d+(?!\.\d) -> 匹配单个小数点实数（如 99.95），同时排除后面还跟着 .数字 的版本号/IP（2.4.0、192.0.2.11）
#   \d{2,}(?!\.\d)   -> 匹配两位以上整数，同样排除多段版本号/IP 的开头段
NUMBER_RE = re.compile(r"(?<![\w.-])(?:\d+\.\d+(?!\.\d)|\d{2,}(?!\.\d))")


def collect_evidence_ids(trace: list[dict[str, Any]]) -> set[str]:
    """从工具调用记录里收集真实出现过的 evidence_id。"""
    ids: set[str] = set()
    for item in trace:
        result = item.get("result") or {}
        if not isinstance(result, dict):
            continue
        # 失败的工具调用不产生证据
        if "code" in result:
            continue
        eid = result.get("evidence_id")
        if isinstance(eid, str) and eid:
            ids.add(eid)
        # 一次调用可以带出多条可引用证据。知识库命中 5 段文档时，
        # 模型引用第 2 段是合法的；只登记第 1 段会把它判成编造。
        for extra in result.get("evidence_ids") or []:
            if isinstance(extra, str) and extra:
                ids.add(extra)
    return ids


# 这些键里的数字不算证据数字：
#   时间戳 2026-11-13T23:52 会贡献 2026/11/13/23/52 一堆数字，
#   evidence_id 里的序号同理。不排除的话，编造的数字很容易撞上，校验形同虚设。
NOISE_KEYS = {
    "ts",
    "time",
    "timestamp",
    "evidence_id",
    "evidence_ids",
    "chunk_id",
    "source",
    "query_id",
    "window_start",
    "window_end",
    "first_sample_at",
    "latest_sample_at",
    "peak_at",
    "first_ts",
    "last_ts",
    "start_ts",
}


def collect_numbers(trace: list[dict[str, Any]]) -> set[str]:
    """递归收集工具返回里的数字，跳过噪声键。"""
    out: set[str] = set()

    def walk(v: Any) -> None:
        if isinstance(v, dict):
            for k, sub in v.items():
                if str(k) in NOISE_KEYS:
                    continue
                walk(sub)
        elif isinstance(v, (list, tuple)):
            for sub in v:
                walk(sub)
        elif isinstance(v, bool):
            return
        elif isinstance(v, (int, float)):
            out.update(NUMBER_RE.findall(str(v)))
            if isinstance(v, float) and v.is_integer():
                out.add(str(int(v)))
        elif isinstance(v, str):
            cleaned = _strip_noise(v)
            out.update(NUMBER_RE.findall(cleaned))
            # 实体名后缀也是合法引用：模型写「10=503.8」指的是
            # hbase-REGIONSERVER-10，这是很自然的简写，不该判成编造。
            # 只登记清洗后真正出现的实体后缀，避免时间戳 2026-11-14 漏出 11/14。
            out.update(re.findall(r"-(\d+)", cleaned))

    for item in trace:
        result = item.get("result") if isinstance(item, dict) else item
        if isinstance(result, dict) and "code" in result:
            continue
        walk(result)
    return out


# 时间戳要从结论正文里剥掉再校验数字。
# 否则「2026-11-14T15:09」会被拆出 15、09 两个数字，
# 模型老老实实引用时间窗口反而被判成编造 —— 实测就是这么误杀的：
# 一条完全正确的结论被驳回两次，直接放弃。
DATETIME_RE = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?")
CLOCK_RE = re.compile(r"(?<!\d)\d{1,2}:\d{2}(?::\d{2})?")


# 证据 id 不是数值断言。模型在推理里会写「（kb:impala-admission:16）」，
# 不剥掉的话末尾的 16 会被当成编造的数字。
# 第一段要求字母开头，所以 "14:05" 这种时间不会被误伤。
EVIDENCE_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]*:[A-Za-z0-9_.:~\-]+")


def _strip_time(text: str) -> str:
    return CLOCK_RE.sub(" ", DATETIME_RE.sub(" ", text))


def _strip_noise(text: str) -> str:
    """校验数字前，先把时间戳和证据 id 拿掉。"""
    return EVIDENCE_RE.sub(" ", _strip_time(text))


def check(final: dict[str, Any], trace: list[dict[str, Any]]) -> list[str]:
    """返回问题列表。空列表表示通过。"""
    problems: list[str] = []

    for key in ("root_cause", "reasoning", "confidence"):
        if key in final and not isinstance(final[key], str):
            problems.append(key + " 必须是文本")
    for key in ("actions", "evidence"):
        values = final.get(key, [])
        if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
            problems.append(key + " 必须是文本数组")
    if problems:
        return problems
    if not (final.get("root_cause", "").strip() or final.get("reasoning", "").strip()):
        return ["请在 root_cause 或 reasoning 里说明结论或证据不足的原因"]

    problems = metric_evidence.check(final, trace)
    if problems:
        return problems
    # 明细正确仍可能出现正文把异常说成正常、把精确读数改写为附近数字。
    problems = claims.conflicts(final, trace)
    if problems:
        return problems

    evidence = final.get("evidence", [])
    known = collect_evidence_ids(trace)

    if not evidence:
        # 本轮所有工具都失败（集群不存在、无权访问）时，
        # 唯一诚实的回答就是「查不到」——这时候索要证据等于逼模型编一个。
        # 反过来，只要有任何一个工具成功过，就必须引用它，否则照样拦。
        if not known:
            if final.get("confidence") == "low":
                return []
            return ["本轮没有查到证据。请说明原因或能力范围，并把 confidence 设为 low"]
        return ["结论里没有任何证据"]

    if not known:
        return ["本轮没有任何工具成功返回，不能下结论"]

    # 同一窗口补采样后有多版读数。只取引用命中的工具返回，未引用的另一版不能为正文背书。
    cited = set(evidence)
    cited_trace = [entry for entry in trace if collect_evidence_ids([entry]) & cited]
    numbers = collect_numbers(cited_trace)

    for item in evidence:
        if item not in known:
            problems.append("证据未引用本轮真实返回的 evidence_id：" + item[:60])

    # 检查结论正文（含处置建议 actions）里的关键数字：
    # 防止模型在 root_cause/reasoning 保持严谨，却在 actions 里顺手编一个阈值或内存配置数字
    action_text = " ".join(str(a) for a in (final.get("actions") or []))
    body = " ".join(
        [
            str(final.get("root_cause", "")),
            str(final.get("reasoning", "")),
            action_text,
        ]
    )
    # 注：这里曾经强制要求「调过 kb_search 就必须引用 kb:」。
    # 实测会让模型连续被驳回、步数耗尽（3 条评测场景因此直接失败），已放弃。
    # 自由文本中的知识库归因由提示词约束，评测按证据前缀统计。

    # 近似值容差 5%。
    # 模型会写「其余节点约 6300」，而工具返回的是 6411.7 —— 这是取了整，不是编造。
    # 但要防的是「凭空造一个 9999」，那种离所有真实值都远，照样拦得住。
    # 阈值定在 5%：够放过取整，又不足以放过量级错误。
    known_floats = []
    for k in numbers:
        try:
            known_floats.append(float(k))
        except ValueError:
            continue

    def _is_approx(n: str) -> bool:
        try:
            v = float(n)
        except ValueError:
            return False
        if v == 0:
            return False
        return any(abs(v - k) / abs(k) <= 0.05 for k in known_floats if k)

    for n in NUMBER_RE.findall(_strip_noise(body)):
        if n not in numbers and not _is_approx(n):
            problems.append("结论里的数字 " + n + " 在工具返回里找不到，疑似编造")

    return problems
