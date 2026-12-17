# -*- coding: utf-8 -*-
"""意图路由：先判断问题类型，再决定起手查什么。

为什么需要：实测发现模型对「HDFS 的 HA 是怎么工作的」这类概念题，
会直接凭记忆作答（还顺手调了两次集群健康检查），既没有依据也没有引用。
而对「HBase 写入变慢」这类故障题，它又会先去翻知识库。

两类问题的正确起手动作是相反的：
  概念/设计/处置类 -> 先 kb_search（必要时 web_search），集群工具基本用不上
  故障定位类       -> 先看集群健康，再查指标日志，最后补知识库

用关键词做**轻量**判定就够了，不需要再调一次模型：
判错了也有兜底——模型仍然可以自己改道，这里只是给它一个起手提示。
"""

from __future__ import annotations

import re

# 概念/咨询类线索词
KNOWLEDGE = (
    # 注意：这里**不能**放「是什么」——「是什么时候开始变慢的」也包含这三个字，
    # 会被判成知识题，模型于是只查知识库，答「无法确定」。
    # 因此只匹配「什么是」「概念是」等更明确的问法。
    "原理",
    "机制",
    "什么是",
    "怎么设计",
    "如何设计",
    "最佳实践",
    "为什么",
    "区别",
    "异同",
    "概念",
    "工作方式",
    "怎么工作",
    "如何工作",
    "介绍",
    "解释",
    "推荐",
    "建议",
    "规范",
    "参数",
    "配置项",
    "怎么配",
    "怎么做",
    "如何做",
    "方案",
    "思路",
    "架构",
    "选型",
    "对比",
)

# 故障类线索词
FAULT = (
    "变慢",
    "很慢",
    "慢查询",
    "异常",
    "报错",
    "故障",
    "报警",
    "告警",
    "挂了",
    "怎么了",
    "有问题",
    "不正常",
    "出错",
    "不可用",
    "连不上",
    # 问时间点 = 要看真实数据，不是查文档
    "什么时候",
    "何时",
    "多久",
    "多长时间",
    "不健康",
    "健康",
    "宕机",
    "失败",
    "超时",
    "积压",
    "升高",
    "飙升",
    "抖动",
    "现在",
    "最近",
    "当前",
    "多少",
    "有没有",
    "看一下",
    "查一下",
    "定位",
    "写块慢",
    "写入慢",
    "等不到资源",
    "资源不足",
    "一直排队",
    "缺块",
)

# 出现具体集群名或实例名，说明用户在问「现在怎么样」，不是在问概念。
# 不加这条的话，「把 RS-12 和 RS-11 对比一下」会因为有「对比」被判成知识题，
# 提示词还会明确告诉模型「不需要调集群工具」。
ENTITY_HINTS = (
    "regionserver",
    "impalad",
    "statestore",
    "hbase-",
    "impala-",
    "hdfs-",
    "yarn-",
    "hive-",
    "zookeeper-",
    "datanode-",
)

# 打招呼/客套。这类问题没有可查的东西，硬走诊断流程只会调一堆无关工具然后被护栏驳回。
GREETING = (
    "你好",
    "您好",
    "hi",
    "hello",
    "哈喽",
    "在吗",
    "在不在",
    "谢谢",
    "感谢",
    "你是谁",
    "你叫什么",
    "你能做什么",
    "你可以做什么",
    "能干什么",
    "介绍一下你",
)

HINTS = {
    "knowledge": (
        "本轮先按【知识/咨询类】问题处理："
        "先用 kb_search 检索内部文档作为依据，内部文档没覆盖再用 web_search 补充。"
        "这类问题**不需要**调用集群健康/指标/日志工具（除非用户明确问集群当前状态）。"
        "回答必须基于检索到的内容，并在 evidence 里引用对应来源。"
    ),
    "chat": (
        "本轮是打招呼或闲聊，**不要调用任何工具**，也不要做诊断。"
        "用一两句话自然回应，顺便说明你能查集群异常、定位慢查询、查错误码处置方案。"
        '只输出 JSON：{"reply": "你的回复"}'
    ),
    "fault": (
        "本轮先按【故障定位类】问题处理："
        "单项查询直接用对应工具，完整排障再串起健康、指标、日志和处置证据。"
        "证据里要同时体现你实际用到的数据来源。"
    ),
}


def _is_pure_greeting(q: str) -> bool:
    """去掉问候语后还剩多少内容。剩得多说明是「你好 + 正事」。"""
    if not any(w in q for w in GREETING):
        return False
    rest = q
    for w in GREETING:
        rest = rest.replace(w, "")
    rest = re.sub(r"[\s,，。!！?？~、.]+", "", rest)
    return len(rest) <= 6


# 只识别带分隔符的明确集群标识，避免把“HBase 集群”中的组件名误判成集群名。
_CLUSTER_ID = r"[a-z][a-z0-9]*(?:[-_.][a-z0-9]+)+"
_CLUSTER_LABEL = re.compile(
    rf"(?<![\w.-])({_CLUSTER_ID})\s*集群|(?:集群名(?:为)?\s*[:：=]?|集群\s*[:：=])\s*({_CLUSTER_ID})(?![\w.-])",
    re.I | re.ASCII,
)


def named_cluster(question: str) -> str | None:
    names = {left or right for left, right in _CLUSTER_LABEL.findall(question)}
    if len(names) == 1:
        return names.pop()
    return None


def classify(question: str, clusters: list[str] | None = None) -> str:
    """按关键词打分。故障线索优先——带「现在/最近/多少」的通常是问现状。"""
    q = (question or "").lower()
    fault_score = sum(1 for w in FAULT if w in q)
    know_score = sum(1 for w in KNOWLEDGE if w in q)

    # 先判闲聊，但要真的只是打招呼。
    # 「你好，某集群的 HBase 怎么了」里也有「你好」，可它是实打实的故障问题——
    # 所以去掉问候语后如果还剩下实质内容，就不算闲聊。
    if fault_score == 0 and know_score == 0 and _is_pure_greeting(q):
        return "chat"

    # 具体实体 > 关键词打分：问到实例就该看数据，哪怕句子里有「对比」「原理」
    if any(cluster.lower() in q for cluster in clusters or []):
        return "fault"
    if re.search(r"(?<![a-z0-9_-])root\.[a-z0-9_-]+", q) or any(h in q for h in ENTITY_HINTS):
        return "fault"

    if fault_score > know_score:
        return "fault"
    if know_score > 0:
        return "knowledge"
    return "unknown"


def hint(question: str) -> str:
    """给模型起手提示。unknown 不提示，保持原有自由度。"""
    kind = classify(question)
    return HINTS.get(kind, "")
