# 从离线示例到交互式诊断

所有 Python 命令在 `backend/` 下执行。首次安装需要下载依赖。准备好 uv 后先看[首页示例与支持的平台](../README.md#在本机复现)，它会创建独立内存库，运行完成即可释放。macOS 请使用原生 Apple Silicon 终端，`uname -m` 应输出 `arm64`。Intel Mac 和 Rosetta 下的 x86-64 Python 未纳入此锁文件。

## 1. 用新数据试一次固定查询

```bash
uv sync --locked --python 3.14
uv run --no-sync python -m scripts.gen_mock_data
uv run --no-sync python -m uvicorn app.main:app --host 127.0.0.1 --port 8010
```

首次造数会在仓库 `data/ops_agent.db` 新建 SQLite 文件。造数命令忽略环境里的数据库地址，路径存在时会停止。请先造数再启动应用。应用默认读取该文件，已有 `OPS_DATABASE_URL` 会覆盖默认值。

数据按当前时间对齐到五分钟。若重新演示，用 `--database ../data/second.db` 指定新文件名，再把输出的 `OPS_DATABASE_URL` 配置到服务进程并重启。切换库也会切换看到的会话。保留旧库便可再次查看原来的会话。

打开 http://127.0.0.1:8010/docs ，选择 `POST /api/v1/skills/metric-rank`，用下面的请求查询角色排名，无需模型。

```json
{"cluster":"demo-hot","metric":"memstore_size_mb","minutes":60}
```

新造数据中，排在第一位的 RegionServer-12 的峰值为 1980 MB。若返回 `no_data`，先检查数据文件是否一致、窗口是否已过期。

## 2. 启动网页

在 `web/` 目录使用 Node.js 24 和 `package.json` 指定的 pnpm 版本。

```bash
pnpm install --frozen-lockfile
pnpm build
```

启动或重启后端，再访问 http://127.0.0.1:8010/ui/ 。开发模式用 `pnpm dev`，前端在 http://127.0.0.1:5173/ui/ 将 `/api` 代理到本机 8010。

## 3. 接入模型

将仓库根目录的 [环境示例](../.env.example) 复制为同级 `.env`，填入 `OPS_LLM_BASE_URL`、`OPS_LLM_MODEL` 及服务要求的 `OPS_LLM_API_KEY`。请求格式为 OpenAI 兼容的 Chat Completions，模型需支持工具调用。若网关不能同时使用工具和 JSON 输出，设置 `OPS_LLM_JSON_WITH_TOOLS=false`。修改后重启应用。

模型会收到问题、对话历史以及工具结果。接远程网关前确认数据可以外发。默认本机演示关闭联网查询、告警和遥测，鉴权模式为 `none`，仅绑定本机。可在 `backend/` 下单独运行 `uv run --no-sync python -m scripts.run_demo`，它会新建内存库并向已配置的模型发起真实请求。

| 集群 | 示例问题 | 需要核实的内容 |
| --- | --- | --- |
| demo-hot | 近一小时 HBase 写入变慢，哪些节点异常？ | 比较 MemStore 和 RPC 队列，回查写入重试日志。 |
| demo-archive | 哪些 Impala 查询发生了溢写？ | 区分查询总耗时、执行计划线索与资源池排队。 |
| demo-hot | 哪个 DataNode 写块最慢？当时 ACK 是多少？ | 比较同一采样点，保留缺失读数。 |
| demo-archive | YARN 哪个队列等待内存最多？ | root.etl 的峰值为 49152 MB，同刻可用内存为 1024 MB。 |

## 4. 需要哪些可选依赖

| uv 参数 | 用途 |
| --- | --- |
| `--extra release` | Alembic 迁移、MySQL 客户端和 OTLP 导出 |
| `--extra documents` | Word、PowerPoint 等文档解析 |
| `--extra retrieval` | 嵌入模型、向量检索、本地分词器适配 |
| `--group test` | 运行回归测试 |

`uv sync` 会按当前参数同步环境，需要多组依赖时一次传齐。后续运行用 `uv run --no-sync` 保留已选扩展。下一步可看[验证方法](verification.md)。
