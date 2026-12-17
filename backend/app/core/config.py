# -*- coding: utf-8 -*-
"""集中配置。

约定：只从环境变量（或 .env）读，代码里不写死地址和密码。
.env 只是本地开发的便利，生产直接设环境变量。
"""

from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

# .env 固定在项目根（ops-agent-harness/.env），不跟随当前工作目录。
# 写死相对路径 ".env" 的话，换个目录启动就读不到配置，是常见的一类神秘故障。
_ENV_FILE = Path(__file__).resolve().parents[3] / ".env"


class Settings(BaseSettings):
    """全部配置项。前缀 OPS_ 避免和其他服务撞名。"""

    model_config = SettingsConfigDict(
        env_file=str(_ENV_FILE),
        env_file_encoding="utf-8",
        env_prefix="OPS_",
        extra="ignore",
    )

    # ---- 应用 ----
    app_name: str = "ops-agent"
    debug: bool = False
    shared_deployment: bool = False
    diagnosis_timeout: float = Field(default=120.0, gt=0, le=600)
    sse_heartbeat_seconds: float = Field(default=10.0, gt=0, le=60)

    # ---- 模型服务（OpenAI 兼容）----
    llm_base_url: str = "http://127.0.0.1:8000/v1"
    llm_api_key: str = ""
    llm_model: str = ""
    llm_provider_name: str = "openai_compatible"
    llm_timeout: int = 60
    llm_max_retries: int = 2
    # 根据网关能力分别控制 JSON 输出与工具调用的组合。
    llm_json_mode: bool = True
    llm_json_with_tools: bool = True
    # 结论 JSON 包含推理链和动作清单，2000 会被截断。
    # 这个值和控制循环里的 "truncated" 出口是绑定的：设小了就直接看不到结论。
    llm_max_tokens: int = Field(default=4000, gt=0)
    # 整个输入请求体的字节上限，独立于模型的输出 token 配额。
    llm_request_max_bytes: int = Field(default=65536, gt=0)
    llm_context_tokens: int = Field(default=0, ge=0)
    llm_token_margin: int = Field(default=256, ge=0)
    llm_tokenizer_dir: str = ""
    llm_single_system_message: bool = False
    # 思考模式开关。DeepSeek 的思考模式要求把 reasoning_content 原样回传，
    # 一旦漏掉就 400。诊断任务不需要推理链，直接关掉最省也最稳。
    llm_reasoning_effort: str = "none"

    # ---- Cloudera Manager ----
    cm_url: str = ""
    cm_user: str = ""
    cm_password: str = ""
    cm_api_version: str = "v40"
    cm_cluster: str = ""
    cm_timeout: int = 30
    cm_ca_file: str = ""

    # ---- HBase 三条访问路径 ----
    hbase_rest_url: str = ""
    hbase_ssh_host: str = ""
    hbase_ssh_user: str = ""
    hbase_ssh_password: str = ""
    hbase_ssh_port: int = 22

    # ---- 鉴权 ----
    # none=本地开发 / apikey=内部对接 / jwt=预留
    auth_mode: str = "none"
    # apikey 模式下的密钥表，JSON：{"key": {"user": "demo", "clusters": ["demo-hot"]}}
    api_keys: str = ""
    shared_tools: str = ""
    shared_mcp_enabled: bool = False
    shared_mcp_hosts: str = "127.0.0.1:*,localhost:*"
    allowed_model_origin: str = ""
    allowed_otlp_origin: str = ""

    # ---- 联网检索 ----
    # 出网代理。留空则从 HTTP(S)_PROXY 环境变量取。
    # 注意：某些环境的 NO_PROXY 包含 [::1]，httpx 会误解析成非法端口，
    # 所以必须 trust_env=False 并显式传 proxy。
    web_proxy: str = ""
    web_enabled: bool = False
    web_timeout: int = 20

    # ---- 可观测性 ----
    # 默认关闭：开发时打开看 span，生产走 OTLP 推 collector
    otel_enabled: bool = False
    otel_exporter: str = "console"  # console / otlp

    # ---- RAG ----
    # 文档目录、向量库后端、模型名都走配置，换实现不改代码
    rag_docs_dir: str = ""
    rag_vector_store: str = "chroma"  # chroma（本地）/ milvus（生产）
    rag_chroma_path: str = ""
    rag_embedding_model: str = "BAAI/bge-m3"
    rag_embedding_device: str = "auto"  # auto / cuda / cpu
    rag_recall: int = 20  # 每路召回多少条，再融合
    rag_top_k: int = 5  # 最终给模型几条
    rag_release_manifest: str = ""

    # ---- 存储----
    # 默认留空：健康检查报的是「有没有配」，不是「有没有默认值」。
    # 给一个看起来像地址的默认值，会让 /health 撒谎。
    # 本地默认走 SQLite；生产填 mysql+pymysql://...
    database_url: str = ""
    db_pool_size: int = Field(default=4, ge=1)
    db_pool_timeout: float = Field(default=2.0, gt=0, allow_inf_nan=False)
    db_mysql_connect_timeout: int = Field(default=4, ge=1)
    db_mysql_read_timeout: int = Field(default=8, ge=1)
    db_mysql_select_ms: int = Field(default=3000, ge=0)
    db_mysql_time_zone: str = "+00:00"
    db_mysql_ca_file: str = ""
    readiness_timeout: float = Field(default=3.0, gt=0, le=30)
    metric_max_gap_seconds: int = Field(default=600, gt=0)
    # 告警任务写应用库。StarRocks 只承载监控数据的有界查询。
    alert_enabled: bool = False
    alert_clusters: str = ""
    alert_feed_key: str = Field(default="monitoring", pattern=r"^[A-Za-z0-9_-]{1,64}$")
    alert_start_seq: int = Field(default=0, ge=0, lt=2**63)
    alert_batch_size: int = Field(default=50, ge=1, le=200)
    alert_poll_seconds: float = Field(default=5, gt=0, le=300, allow_inf_nan=False)
    alert_max_age_minutes: int = Field(default=60, ge=1, le=1440)
    alert_max_attempts: int = Field(default=2, ge=1, le=5)
    alert_recovery_max_ms: float = Field(default=500, gt=0, allow_inf_nan=False)
    alert_worker_api_key: str = ""
    alert_fixture_db: str = ""
    alert_wecom_webhooks: str = ""
    alert_ui_url: str = ""
    starrocks_url: str = ""
    starrocks_metrics: bool = False
    starrocks_pool_size: int = Field(default=2, ge=1, le=16)
    starrocks_query_seconds: int = Field(default=3, ge=1, le=10)
    starrocks_ca_file: str = ""

    mysql_dsn: str = ""
    redis_url: str = ""
    milvus_uri: str = ""


@lru_cache
def get_settings() -> Settings:
    """单例。lru_cache 保证进程内只解析一次。"""
    return Settings()
