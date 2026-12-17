# 让审核过的案例进入检索

同一故障可能有多个版本的处理记录。要先决定当前身份可以查哪些文档，再决定哪些结果与问题相关。项目为本地试用和按版本发布提供两种入口。

## 本地样例

默认从 [examples/kb](../examples/kb) 读取四篇原创 Markdown。内置手册使用 v2 切分，短于 80 字的段落也保留，四篇手册的八个小节都可以检索。BM25 按分词结果建立内存索引。[样例测试](../backend/tests/test_sample_kb.py)检查网页问题的首条结果是否包含答案，以及评测能否识别引错手册的情况，无需下载嵌入模型。

```bash
uv run --no-sync python -m unittest tests.test_sample_kb
```

如果只用 BM25，运行上述测试即可。需要在本地混合检索时，可选 Chroma 或 Milvus。内置手册的切片编号新增内容摘要，向量单独存入 `kb_examples_v2`。升级后若新集合为空，查询先用 BM25，旧集合保持原样。使用 `OPS_RAG_DOCS_DIR` 指向其他目录时，仍沿用原来的 v1 编号和 `kb_chunks` 集合。

在 `backend/` 下确认文档目录、向量库和模型配置后，按需建立样例向量索引。首次使用可能下载嵌入模型。

```bash
uv sync --locked --python 3.14 --extra retrieval
uv run --no-sync python -m scripts.build_index
```

已有数据时脚本默认跳过建索引。`--reset` 会清空所选集合，只能用于明确隔离的测试环境。需要稳定切换的知识库走下面的发布路径。

## 按范围发布

1. [文档接口](../backend/app/api/knowledge.py)接受会话草稿、文本和上传文件。文档版本经人工审核后才可随发布任务进入索引。可选文件解析依赖由 `--extra documents` 安装。
2. [发布脚本](../backend/scripts/release_kb.py)为候选版本创建新集合，使用明确指定的本地嵌入模型。`--include-archives` 才会纳入已审核案例。输入的评测集必须同时包含可回答问题与应当无结果的问题。
3. [检索逻辑](../backend/app/rag/release.py)对两路召回施加相同文档范围、快照和版本过滤。Milvus 原生 BM25 找关键词，稠密向量找相近语义。带点号的配置项或带连字符的错误码需要精确匹配。RRF 根据各路排名融合结果，避免直接拿两种分数比较。
4. 发布检查要求正例首个文档正确，负例无命中。通过后更新指定范围的版本清单。若读取异常，可切回保留的前一版本。清理旧集合前要为在途查询留出时间，已删除的版本无法依靠指针恢复。

当 `OPS_RAG_RELEASE_MANIFEST` 已配置或进入共享模式时，`kb_search` 走发布路径。共享身份缺少文档范围时拒绝检索。版本和权限优先于新旧排序，一份更新但不适用的案例不会仅凭日期获得访问资格。

## 可选的 Milvus 实验

在本机准备 Milvus 和本地 bge-m3 模型目录。在 `backend/` 下运行，最后一个参数替换为实际模型位置。

```bash
uv sync --locked --python 3.14 --extra retrieval
uv run --no-sync python -m scripts.verify_infrastructure_kb --model ../models/bge-m3
```

脚本连接本机回环地址的 19530 端口。新建随机集合，写入 HDFS 和 YARN 两条合成案例，校验两次命中和四次错集群或错组件无命中，然后清理本轮集合。该实验不修改已有知识库的版本指针，也不评估真实故障的召回率。
