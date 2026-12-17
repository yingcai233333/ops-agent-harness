# 服务、工具与数据边界

本地 API 前缀为 `/api/v1`。启动方法见[运行指南](getting-started.md)。FastAPI 的 `/docs` 会展示当前请求结构。调试时只使用虚构数据。

## 对话与回放

向 `POST /api/v1/chat/stream` 提交以下 JSON。该示例需要模型服务，并把排查范围限制到一个集群和一个工具。

```json
{
  "question": "最近60分钟哪个DataNode写块最慢？当时ACK是多少？",
  "request_id": "hdfs-demo-01",
  "scope": {
    "cluster": "demo-hot",
    "minutes": 60,
    "tools": ["hdfs_datanode_io"]
  }
}
```

[对话处理](../backend/app/api/chat.py)通过 SSE 推送步骤、工具调用与结果。读取端必须检查完成事件，连接断开不能当作诊断成功。已完成的请求以同一身份和相同请求内容重试时可复用结果。想重新查最新数据应换一个请求 ID。预期断连和回放行为见[服务测试](../backend/tests/test_chat_api.py)及[前端解析测试](../web/tests)。

## 工具目录

| 场景 | 已注册的工具 |
| --- | --- |
| 拓扑和事件 | `cm_cluster_health`、`cm_service_status`、`cm_events` |
| 指标和对比 | `cm_service_metrics`、`cm_tsquery`、`cm_metric_rank`、`metric_compare` |
| 日志 | `log_summary`、`query_logs` |
| HBase、Impala | `hbase_region_balance`、`impala_slow_queries`、`impala_query_detail`、`impala_pool_stats` |
| HDFS、YARN | `hdfs_datanode_io`、`yarn_queue_pressure` |
| 文档与可选联网检索 | `kb_search`、`web_search`、`web_fetch` |

注册清单用于描述能力。实际执行还要检查用户和任务范围。固定查询入口 `POST /api/v1/skills/metric-rank` 内部调用 `cm_metric_rank`，不重复计为第 19 个工具。各工具的时间限制单独定义。HDFS 写块与 YARN 队列排名上限为 120 分钟，显式窗口含起点、不含终点，时间戳必须携带时区。

## MCP

在 `backend/` 目录通过 `uv run --no-sync python -m scripts.run_mcp` 启动本地 stdio 服务。客户端应将工作目录设在 `backend/`。该入口按本地数据库中的集群工作，仅适用于可信单用户环境。`uv run --no-sync python -m scripts.test_mcp` 可验证工具发现、结构化响应与失败路径。

[共享 MCP 入口](../backend/app/mcp/server.py)是独立的 Streamable HTTP 应用工厂，要求显式启用共享模式、允许主机和鉴权设置。共享服务不应直接暴露本地 stdio。前端 SSE 与 MCP 是不同的接口。

## 数据和副作用

- [监控数据源](../backend/app/store/monitoring.py)按上下文选择应用库或 StarRocks。接入前需对照对象名、时间精度、时区和指标单位。默认样例不会访问任何真实集群。
- [告警样例](../backend/scripts/gen_alert_fixture.py)在新目录生成应用库和告警源。启用工作进程前检查告警范围、模型网关和通知配置。实际处置由人完成。审核过的案例按[知识库发布流程](retrieval.md)生效。
- [健康检查](../backend/app/api/health.py)区分 `GET /api/v1/health` 和 `GET /api/v1/ready`。健康接口只显示配置状态，不能证明远端服务可用。可选 OpenTelemetry 追踪见[追踪实现](../backend/app/obs/tracing.py)。
- [Nginx 配置](../deploy/nginx/ops-agent.conf)对 SSE 关闭缓冲，单独把[两次读取之间的空闲超时](https://nginx.org/en/docs/http/ngx_http_proxy_module.html#proxy_read_timeout)设为 180 秒。普通路由仍为 30 秒。应用默认每 10 秒发一次空闲心跳，`OPS_SSE_HEARTBEAT_SECONDS` 最长可设为 60 秒。整轮时限由 `OPS_DIAGNOSIS_TIMEOUT` 独立控制，默认 120 秒。
- 对外部署还需配置传输加密、访问控制、请求限流与审计。默认联网工具关闭。不要将模型密钥、真实日志、告警回调地址或运行数据库提交到 Git。
