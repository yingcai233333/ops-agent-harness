# 怎样验证一次修改

在 `backend/` 下运行下列命令。完整的持续集成步骤见 [Verify](../.github/workflows/verify.yml)。默认流水线不使用模型密钥、外部集群或线上告警源。

```bash
uv sync --locked --python 3.14 --extra release --extra documents --group test
uv run --no-sync python -m unittest discover -s tests
uv run --no-sync python -m scripts.test_mcp
uv run --no-sync python -m scripts.demo_evidence
uv run --no-sync python -m scripts.replay_harness --record window.json
uv run --no-sync python -m scripts.replay_harness --replay window.json
uv run --no-sync python -m scripts.replay_build
```

录制只写新文件。重复录制时换一个文件名。窗口回放使用固定的模型调用序列，实际执行参数校验、工具调度和数据库查询，再保存判定所需的信息。读取已录制样本时只复核判定。它衡量执行约束的行为，不能当成大模型的根因诊断准确率。

| 检查 | 重点看什么 |
| --- | --- |
| [固定窗口的 13 组对照](../backend/scripts/replay_harness.py) | 显式边界、时区、越界、重复调用与实际读取次数。 |
| [构建排查的 9 组对照](../backend/scripts/replay_build.py) | 替换策略后仍能处理错误引用、非法工具、超预算和限次改写。预期被拒的用例必须拒绝才算通过。 |
| [告警工作流](../backend/tests/test_alert_workflow.py) | 告警消费、重复投递、初诊、恢复核验及并发状态更新。 |
| [上下文](../backend/tests/test_context_budget.py)与[证据关联](../backend/tests/test_metric_evidence.py) | 同一字段有多种时间或对象来源时，只能引用本轮已见的相应事实。 |
| [造数隔离](../backend/tests/test_demo_fixture.py) | 拒绝复用现有文件，内存演示不继承应用数据库。 |

前端在 `web/` 目录依次执行 `pnpm install --frozen-lockfile`、`pnpm run format:check`、`pnpm typecheck`、`pnpm test` 和 `pnpm build`。

## 可选的真实模型检查

[模型探针](../backend/scripts/verify_infrastructure_models.py)每次建立临时合成库，可接本机 Ollama 或显式配置的远程模型。测试本机时，准备 `qwen3.5:9b` 和与模型匹配的分词器，按实际位置替换路径。分词器与模型权重不随代码分发。

```bash
uv sync --locked --python 3.14 --extra retrieval
uv run --no-sync python -m scripts.verify_infrastructure_models --target local --tokenizer ../models/qwen-tokenizer
uv run --no-sync python -m scripts.verify_local_model --tokenizer ../models/qwen-tokenizer
```

本地复验使用 4096 token 预算，预留 768 个输出 token 与 256 个余量。可用输入为 3072。完整 18 个工具描述和空用户消息在本次分词器下已约 4797 token，所以按任务限定为单个工具。实际验证覆盖 HDFS 和 YARN 排名、未知集群、无样本窗口和长历史下的健康检查。未知集群在服务端拒绝，模型调用次数为零。实际模型输出可能变化。

[混合检索实验](retrieval.md)需要本地 Milvus 和嵌入模型。上述隔离环境结果仅说明这些具体用例的执行行为。生产数据库负载、告警误报率和实际处置耗时需要独立观测。
