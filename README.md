# Ops Agent Harness

**一个能核对诊断证据的只读 Agent。** 面向 HBase、Impala、HDFS 和 YARN，支持从对话或告警开始排查。模型选择下一步查什么，后端限制可查范围，并核对结论能否由本轮证据支持。排障人员可以回查日志、记录处置、核验恢复情况，再将审核后的案例用于检索。

[快速运行](docs/getting-started.md) · [执行架构](docs/architecture.md) · [证据与上下文](docs/evidence.md) · [API 与 MCP](docs/interfaces.md) · [知识库发布](docs/retrieval.md) · [验证范围](docs/verification.md)

## Agent Harness 架构

[通用执行循环](backend/app/agent/loop.py)控制每轮能走多少步、何时重试和何时结束。任务入口为本轮指定一套[业务策略（TurnPolicy）](backend/app/agent/turn.py)，由它决定如何调用工具、裁剪结果和核验证据。

[![Agent Harness 架构图。通用执行循环管理上下文预算、工具调度、重试与终止、执行轨迹，通过业务策略接口支持 CDP 集群诊断与离线构建诊断。](docs/assets/agent-harness.png)](docs/assets/agent-harness.png)

[CDP 诊断策略](backend/app/agent/cdp.py)用于集群排障。图右侧的[构建诊断策略](backend/scripts/replay_build.py)仅用于离线回放，通过模拟构建状态和失败步骤验证同一套执行循环能否跨业务复用。

## 两个读数都是真的，为什么结论会错？

问一个具体问题。**写块最慢的时候，DataNode 等待写入确认（ACK）用了多久？**

同一台节点的两个采样点如下，完整数据由[合成场景脚本](backend/scripts/gen_mock_data.py)生成。T 为本轮最后一个采样点。

| 采样点 | 写块平均耗时 | ACK 往返耗时 |
| --- | ---: | ---: |
| T − 15 分钟 | **420 ms** | **95 ms** |
| T − 10 分钟 | 170 ms | 130 ms |

如果分别取两列最大值，就会得到“写块最慢时 ACK 为 130 ms”。两个数字在工具响应里都能找到，但它们相差五分钟。这里要先找出写块平均耗时最高的那一行，再读该行的 ACK。后端会将这个关联随证据一起返回，并检查正文中明确声称的同时刻读数。

### 在本机复现

在 Windows x64、Linux x86-64 或 macOS（Apple Silicon，原生 arm64）上安装 Git 和 [uv](https://docs.astral.sh/uv/getting-started/installation/) 后执行。这个示例使用内存 SQLite，只运行本地工具和校验逻辑，无需模型密钥、集群或向量数据库。

```bash
git clone https://github.com/yingcai233333/ops-agent-harness.git
cd ops-agent-harness/backend
uv sync --locked --python 3.14
uv run --no-sync python -m scripts.demo_evidence
```

```text
hdfs-DATANODE-12 | 写块平均耗时峰值 420 ms | 同刻 ACK 95 ms | 全窗 ACK 峰值 130 ms
通过 | 写块峰值时刻 ACK 为 95 ms
拒绝 | 写块峰值时刻 ACK 为 130 ms 正文同一时刻的伴随读数与所引峰值行不符，请保留服务端显示的原始读数
```

[演示源码](backend/scripts/demo_evidence.py)在同一个时间窗调用两个工具，用同一组引用构造两条候选结论。如果错误结论也能通过，进程会以非零状态退出。[交互式诊断](docs/getting-started.md)另需兼容工具调用的模型服务。

## 一轮诊断怎样执行

[一次对话的流程图](docs/architecture.md#一次对话的路径)展示了工具请求和候选结论分别经过哪些检查，以及哪些固定查询可以直接返回。

| 设计问题 | 实现 | 可复现的检查 |
| --- | --- | --- |
| 换一个业务，执行循环要重写吗？ | [TurnPolicy](backend/app/agent/turn.py)提供工具调用、裁剪和验收规则。[run_plan](backend/app/agent/loop.py)控制步数、时限和重试。 | [构建故障回放](backend/scripts/replay_build.py)用另一组工具和策略覆盖 9 种结果。 |
| 相同查询反复执行怎么办？ | [RepeatGuard](backend/app/tools/execution.py)只拦截满足条件的连续固定窗口读取，按返回内容区分观测版本。 | [窗口回放](backend/scripts/replay_harness.py)记录执行决定和实际读取次数。 |
| 裁剪掉的原文还能被引用吗？ | [请求预算](backend/app/agent/context_budget.py)限制字节数与可选的 token 数。[TurnState](backend/app/agent/turn.py)保存工具结果第一次发给模型的内容。 | [多轮上下文测试](backend/tests/test_context_budget.py)区分已见证据和从未发送的字段。 |
| 工具返回有缺口怎么办？ | [基础设施查询](backend/app/tools/infrastructure.py)区分空窗口、采样滞后和同刻冲突，保留其他有效对象。 | [同窗对照](backend/tests/test_infrastructure.py)覆盖错节点、错队列、伴随指标和补采。 |

## 代码入口与边界

- **服务**　[FastAPI](backend/app/main.py)提供 SSE 对话、固定排名、会话、告警和知识归档接口。[Vue 前端](web/src/App.vue)展示工具进度、证据及处置记录。
- **工具**　[注册表](backend/app/tools/registry.py)有 18 个只读工具。任务实际获准的工具随身份和范围变化。联网工具默认关闭。MCP 与应用复用工具实现。
- **知识**　[四篇示例手册](examples/kb)可直接做 BM25 检索。可选 Milvus、bge-m3 与 RRF 混合检索，支持候选版本评测和回滚。

本仓库使用虚构的集群、对象与日志进行可重复验证。只读指对被诊断系统的操作，应用自身会写入会话、告警状态和知识草稿。系统不执行修复命令。实际集群接入、生产权限和性能需要在目标环境另行验证。
