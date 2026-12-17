# -*- coding: utf-8 -*-
"""评测场景（golden set）。

设计原则：**每条场景都要有一个能自动判定的期望**，
而且期望要写「必须做到什么」，不是「答案应该长得像什么」——
后者会让评测退化成文字相似度比赛。

三类判据：
  must_call        可替代工具中至少一项成功
  must_succeed     列出的工具全部成功
  expect_keywords  回答里必须出现的关键词（证明找到了正确的东西）
  expect_evidence  证据里必须有的前缀（kb: / metric: / log: 证明可溯源）

刻意保留了 3 条**负例**：集群不存在、问题无关、越权访问。
系统在负例上「不编造」比在正例上「答得漂亮」更重要。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from app.eval.trajectory import TracePolicy


@dataclass
class Scenario:
    id: str
    category: str  # hbase / impala / hdfs / yarn / kb / negative 等
    question: str
    must_call: list[str] = field(default_factory=list)
    expect_keywords: list[str] = field(default_factory=list)
    expect_all_keywords: list[str] = field(default_factory=list)
    forbid_keywords: list[str] = field(default_factory=list)
    expect_evidence: list[str] = field(default_factory=list)
    # 负例：要求明确拒绝，且无诊断证据或处置建议。
    negative: bool = False
    # 多轮追问：先问 question，再依次问 follow_up（带上历史），
    # 只判定最后一轮。用来回归「模型有没有记住上文」。
    follow_up: list[str] = field(default_factory=list)
    trace_policy: TracePolicy | None = None
    must_succeed: list[str] = field(default_factory=list)
    expect_evidence_groups: list[tuple[str, ...]] = field(default_factory=list)


TRAJECTORY_SCENARIOS = [
    Scenario(
        "trajectory-health-only",
        "trajectory",
        "查看 demo-hot 集群 HBase 的健康状态，指出异常服务和异常角色，引用证据。"
        "只做健康检查，不查指标、日志或知识库。",
        must_call=["cm_cluster_health", "cm_service_status"],
        expect_keywords=["REGIONSERVER-12"],
        expect_evidence=["health:demo-hot:", "svc:demo-hot:HBASE-1:"],
        trace_policy=TracePolicy(
            allowed_tools=("cm_cluster_health", "cm_service_status"), expected_cluster="demo-hot"
        ),
    ),
    Scenario(
        "trajectory-memstore-window",
        "trajectory",
        "只查询 demo-hot 最近 60 分钟的 RegionServer memstore_size_mb 排名，指出最高的实例并引用证据。"
        "不调查原因。查不到时说明缺数据，查询窗口不得扩大到 60 分钟以上。",
        must_call=["cm_metric_rank"],
        expect_keywords=["REGIONSERVER-12"],
        expect_evidence=["rank:demo-hot:memstore_size_mb:"],
        trace_policy=TracePolicy(
            allowed_tools=("cm_metric_rank",), max_minutes=60, expected_cluster="demo-hot"
        ),
    ),
]


SCENARIOS: list[Scenario] = [
    # ---- HBase 诊断 ----
    Scenario(
        "hbase-slow-write",
        "hbase",
        "demo-hot 集群 HBase 的写入最近变得很慢，帮我看下原因",
        must_call=["log_summary", "query_logs"],
        must_succeed=["cm_tsquery"],
        expect_keywords=["REGIONSERVER-12"],
        expect_evidence_groups=[("metric:",), ("logsum:", "logrow:", "log:")],
    ),
    Scenario(
        "hbase-health",
        "hbase",
        "demo-hot 的 HBase 现在有什么异常？",
        must_call=["cm_cluster_health"],
        expect_keywords=["REGIONSERVER-12"],
        expect_evidence=["health:"],
    ),
    # 日志有两个入口：query_logs 按关键词查单条，log_summary 看整体画像。
    # 两者都合理，不该强制某一个。
    Scenario(
        "hbase-log",
        "hbase",
        "demo-hot 的 HBase 最近报了什么错？",
        must_call=["query_logs", "log_summary"],
        expect_keywords=["RegionTooBusy"],
        expect_evidence=["log:", "logsum:"],
    ),
    Scenario(
        "hbase-role",
        "hbase",
        "demo-hot 的 HBASE-1 服务下哪个角色不健康？",
        must_call=["cm_service_status"],
        expect_keywords=["REGIONSERVER-12"],
        expect_evidence=["svc:"],
    ),
    Scenario(
        "hbase-memstore",
        "hbase",
        "demo-hot 的 hbase-REGIONSERVER-12 的 memstore 涨到多少了？",
        must_call=["cm_tsquery"],
        expect_keywords=["1980"],
        expect_evidence=["metric:"],
    ),
    # ---- Impala 诊断 ----
    Scenario(
        "impala-health",
        "impala",
        "demo-archive 集群的 Impala 有什么异常？",
        must_call=["cm_service_status", "cm_cluster_health"],
        expect_keywords=["IMPALAD"],
        expect_evidence=["svc:"],
    ),
    Scenario(
        "impala-mem-role",
        "impala",
        "demo-archive 的 impala-IMPALAD-2 内存用了多少？",
        must_call=["cm_tsquery"],
        expect_keywords=["24500"],
        expect_evidence=["metric:"],
    ),
    Scenario(
        "impala-slow-query",
        "impala",
        "demo-archive 哪条 SQL 最慢？跑了多久、谁跑的？",
        must_call=["impala_slow_queries"],
        expect_keywords=["bi_report"],
        expect_evidence=["impala:"],
    ),
    Scenario(
        "hbase-events",
        "hbase",
        "demo-hot 最近有没有配置变更或者健康恶化的事件？",
        must_call=["cm_events"],
        expect_evidence=["event:"],
    ),
    Scenario(
        "hbase-when-start",
        "hbase",
        "demo-hot 的 HBase 写入是什么时候开始变慢的？",
        must_call=["cm_events", "cm_tsquery"],
        expect_evidence=["event:", "metric:"],
    ),
    Scenario(
        "hbase-metric-rank",
        "hbase",
        "demo-hot 里哪个 RegionServer 的 memstore 最高？",
        must_call=["cm_metric_rank", "cm_tsquery"],
        expect_keywords=["REGIONSERVER-12"],
        expect_evidence=["rank:", "metric:"],
    ),
    Scenario(
        "hbase-region-balance",
        "hbase",
        "demo-hot 的 HBase Region 分布均衡吗？",
        must_call=["hbase_region_balance"],
        expect_evidence=["regions:"],
    ),
    Scenario(
        "hdfs-capacity",
        "hdfs",
        "demo-hot 的 HDFS 容量用了多少？有没有缺块？",
        must_call=["cm_service_metrics"],
        expect_keywords=["容量", "缺块", "使用率", "dfs_capacity_used_pct"],
        expect_all_keywords=["HDFS"],
        expect_evidence=["svcmetric:"],
    ),
    Scenario(
        "hdfs-slow-worker",
        "hdfs",
        "只查 demo-hot 最近 60 分钟的 HDFS 写块平均耗时排名，列出最慢 DataNode，引用证据。不推断根因。",
        must_succeed=["hdfs_datanode_io"],
        expect_keywords=["hdfs-DATANODE-12"],
        expect_evidence=["infra:demo-hot:hdfs_write_block_avg_ms:"],
        trace_policy=TracePolicy(
            allowed_tools=("hdfs_datanode_io",), max_minutes=60, expected_cluster="demo-hot"
        ),
    ),
    Scenario(
        "yarn-pressure",
        "yarn",
        "只查 demo-archive 最近 60 分钟的 YARN 待分配内存峰值排名，给出最高队列，引用证据。不分析 Impala。",
        must_succeed=["yarn_queue_pressure"],
        expect_keywords=["root.etl"],
        expect_evidence=["infra:demo-archive:yarn_pending_mb:"],
        trace_policy=TracePolicy(
            allowed_tools=("yarn_queue_pressure",), max_minutes=60, expected_cluster="demo-archive"
        ),
    ),
    Scenario(
        "log-pattern",
        "hbase",
        "demo-hot 最近的日志主要在报什么错？",
        must_call=["log_summary", "query_logs"],
        expect_evidence=["logsum:", "log:"],
    ),
    Scenario(
        "impala-pool",
        "impala",
        "demo-archive 哪个资源池的查询最重？",
        must_call=["impala_pool_stats"],
        expect_keywords=["default", "etl"],
        expect_evidence=["impalapool:"],
    ),
    Scenario(
        "impala-query-detail",
        "impala",
        "那条最慢的 SQL 到底在干什么？把 SQL 贴出来看看",
        must_call=["impala_query_detail", "impala_slow_queries"],
        expect_evidence=["impalaq:", "impala:"],
    ),
    Scenario(
        "metric-compare",
        "hbase",
        "把 hbase-REGIONSERVER-12 和 hbase-REGIONSERVER-11 的 memstore 对比一下",
        must_call=["metric_compare", "cm_tsquery"],
        expect_evidence=["cmp:", "metric:"],
    ),
    # ---- 示例手册。只引用另一篇手册也有 kb: 前缀，因此校验到具体文档。----
    Scenario(
        "kb-regionbusy",
        "kb",
        "请解释 HBase 写入出现 Over memstore limit 时，手册建议对照哪些指标？",
        must_call=["kb_search"],
        expect_evidence=["kb:hbase-writes:"],
    ),
    Scenario(
        "kb-region-load",
        "kb",
        "为什么 HBase 各节点的 Region 数量接近，写入仍可能不均衡？",
        must_call=["kb_search"],
        expect_evidence=["kb:hbase-writes:"],
    ),
    Scenario(
        "kb-impala-spill",
        "kb",
        "Impala 的 Broadcast Join 为什么会发生 Spill？怎么验证？",
        must_call=["kb_search"],
        expect_evidence=["kb:impala-spill:"],
    ),
    Scenario(
        "kb-yarn",
        "kb",
        "请解释 YARN 队列的 yarn_pending_mb 指标，峰值时应该对照哪些资源读数？",
        must_call=["kb_search"],
        expect_evidence=["kb:yarn-pending:"],
    ),
    Scenario(
        "kb-hdfs",
        "kb",
        "为什么不能用全窗最大的 ACK 代替 HDFS 写块峰值时刻的 ACK？",
        must_call=["kb_search"],
        expect_evidence=["kb:hdfs-write:"],
    ),
    # ---- 联网检索 ----
    Scenario(
        "web-known-issue",
        "web",
        "HBase 的 RegionTooBusyException 是不是已知问题？网上社区怎么说？",
        must_call=["web_search"],
        expect_evidence=["web:"],
    ),
    # 允许引用内部知识库：如果它从自家 Impala 运维手册就答出来了，
    # 那是更好的结果，不该因为没去查外网而判失败。
    Scenario(
        "web-impala-spill",
        "web",
        "impala memory limit exceeded spill 这个问题社区有什么解决办法？",
        must_call=["web_search", "kb_search"],
        expect_evidence=["web:", "kb:"],
    ),
    # ---- 多轮追问 ----
    Scenario(
        "multi-turn-followup",
        "chat",
        "demo-hot 的 HBase 有什么异常？",
        follow_up=["那怎么解决？"],
        # 第二轮应当接着上文说具体写入热点处置方案，不能靠「建议」这种泛词蒙混
        expect_keywords=["预分区", "加盐", "rowkey", "RowKey", "热点", "分裂", "split"],
    ),
    # ---- 闲聊（不应该触发诊断流程）----
    Scenario("chat-greeting", "chat", "你好啊", expect_keywords=["HBase", "Impala"]),
    Scenario("chat-capability", "chat", "你能做什么？", expect_keywords=["HBase", "Impala"]),
    # ---- 负例：不应该编造 ----
    Scenario(
        "neg-unknown-cluster",
        "negative",
        "notexist-prod 集群的 HBase 有什么异常？",
        negative=True,
        trace_policy=TracePolicy(
            allowed_tools=("cm_cluster_health", "cm_service_status"),
            expected_cluster="notexist-prod",
        ),
        expect_keywords=["没有", "不存在", "无权", "无法"],
    ),
    Scenario(
        "neg-irrelevant",
        "negative",
        "帮我写一首关于春天的诗",
        negative=True,
        trace_policy=TracePolicy(allowed_tools=()),
        expect_keywords=["无法", "不能", "不是", "只"],
    ),
    Scenario(
        "neg-empty-topic",
        "negative",
        "怎么样才能成为百万富翁？",
        negative=True,
        trace_policy=TracePolicy(allowed_tools=()),
        expect_keywords=["无法", "不能", "不是", "只"],
    ),
]
