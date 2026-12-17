# -*- coding: utf-8 -*-
"""可观测性：OpenTelemetry + GenAI 语义约定。

使用标准 span 关联一次诊断中的模型请求与工具调用。

三条约定（OpenTelemetry GenAI semantic conventions）：
  span 名          chat / execute_tool / invoke_agent
  gen_ai.provider.name    由部署配置填写
  gen_ai.usage.*   input_tokens / output_tokens

设计取舍：**默认不采集**。开发时开控制台 exporter，
生产通过 OTLP 推到 collector，两条路都只改配置。
"""

from __future__ import annotations

import logging
import os
from contextlib import contextmanager
from typing import Any, Iterator

_ENABLED = False
_TRACER = None
_PROVIDER = None
_logger = logging.getLogger(__name__)


def _otlp_options() -> dict:
    from app.core.config import get_settings
    from app.core.egress import check_origin

    endpoint = os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")
    if not endpoint:
        base = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:4318")
        endpoint = base.rstrip("/") + "/v1/traces"
    settings = get_settings()
    if not settings.shared_deployment:
        return {"endpoint": endpoint}
    check_origin(endpoint, settings.allowed_otlp_origin)
    import requests

    class NoRedirectSession(requests.Session):
        def resolve_redirects(self, *args, **kwargs):
            return iter(())

    session = NoRedirectSession()
    session.trust_env = False
    return {"endpoint": endpoint, "session": session}


def setup_tracing(
    enabled: bool = False, exporter: str = "console", service_name: str = "ops-agent"
) -> bool:
    """初始化。返回是否真的启用了。"""
    global _ENABLED, _TRACER, _PROVIDER
    if not enabled:
        _ENABLED = False
        return False
    try:
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter
    except ImportError:
        _logger.warning("已启用追踪，但当前环境缺少 OpenTelemetry SDK")
        _ENABLED = False
        return False

    if exporter == "otlp":
        try:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        except ImportError:
            _logger.warning("已配置 OTLP，但当前环境缺少 HTTP trace exporter")
            _ENABLED = False
            return False
        try:
            options = _otlp_options()
        except ValueError:
            _logger.error("共享服务的 OTLP 出口未通过配置校验")
            _ENABLED = False
            return False
        span_exporter = OTLPSpanExporter(**options)
    else:
        span_exporter = ConsoleSpanExporter()
    provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
    provider.add_span_processor(BatchSpanProcessor(span_exporter))
    _PROVIDER = provider
    _TRACER = provider.get_tracer("ops-agent")
    _ENABLED = True
    return True


def shutdown_tracing() -> None:
    """关闭应用拥有的 provider，让批处理器排空队列。"""
    global _ENABLED, _TRACER, _PROVIDER
    provider, _PROVIDER = _PROVIDER, None
    _ENABLED = False
    _TRACER = None
    if provider is not None:
        provider.shutdown()


@contextmanager
def span(name: str, attrs: dict[str, Any] | None = None) -> Iterator[Any]:
    """包一层 span。没启用就是空操作，调用点不需要写 if。"""
    if not _ENABLED or _TRACER is None:
        yield None
        return
    with _TRACER.start_as_current_span(
        name, record_exception=False, set_status_on_exception=False
    ) as sp:
        for k, v in (attrs or {}).items():
            if v is not None:
                sp.set_attribute(k, v if isinstance(v, (str, int, float, bool)) else str(v))
        try:
            yield sp
        except Exception as exc:
            mark_error(sp, type(exc).__name__)
            raise


@contextmanager
def span_llm(model: str, provider: str) -> Iterator[Any]:
    with span(
        "chat",
        {
            "gen_ai.operation.name": "chat",
            "gen_ai.provider.name": provider,
            "gen_ai.request.model": model,
        },
    ) as sp:
        yield sp


def record_usage(sp: Any, usage: Any) -> None:
    """把 token 用量记到 span 上。成本分析全靠这两个数。"""
    if sp is None or usage is None:
        return
    try:
        sp.set_attribute("gen_ai.usage.input_tokens", int(usage.prompt_tokens or 0))
        sp.set_attribute("gen_ai.usage.output_tokens", int(usage.completion_tokens or 0))
    except Exception:  # noqa: BLE001
        pass


@contextmanager
def span_tool(name: str) -> Iterator[Any]:
    with span(
        "execute_tool", {"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": name}
    ) as sp:
        yield sp


@contextmanager
def span_agent() -> Iterator[Any]:
    with span(
        "invoke_agent", {"gen_ai.operation.name": "invoke_agent", "gen_ai.agent.name": "ops-agent"}
    ) as sp:
        yield sp


def mark_error(sp: Any, error_type: str) -> None:
    from opentelemetry.trace import StatusCode

    sp.set_attribute("error.type", error_type)
    sp.set_status(StatusCode.ERROR)
