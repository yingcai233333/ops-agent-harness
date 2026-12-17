# -*- coding: utf-8 -*-
"""FastAPI 入口。"""

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse
from fastapi.staticfiles import StaticFiles

from app.agent.loop import ModelGateway, close_tracing
from app.api import alerts, chat, conversations, health, knowledge, skills
from app.core.config import get_settings

settings = get_settings()


@asynccontextmanager
async def lifespan(app: FastAPI):
    gateway = ModelGateway()
    app.state.model_gateway = gateway
    try:
        yield
    finally:
        try:
            await gateway.close()
        finally:
            app.state.model_gateway = None
            await asyncio.to_thread(close_tracing)


app = FastAPI(
    title="ops-agent",
    description="双集群只读诊断 Agent，覆盖 HBase、Impala、HDFS、YARN",
    version="0.1.0",
    lifespan=lifespan,
)

# 前端是独立工程，开发期跨域；生产由同一个网关转发，这条中间件可以关掉。
# origins 写死而不是 * ：带 cookie/凭证的请求不能用通配符。
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://127.0.0.1:5173", "http://localhost:5173"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(health.router, prefix="/api/v1")
app.include_router(chat.router, prefix="/api/v1")
app.include_router(conversations.router, prefix="/api/v1")
app.include_router(skills.router, prefix="/api/v1")
app.include_router(alerts.router, prefix="/api/v1")
app.include_router(knowledge.router, prefix="/api/v1")


@app.get("/")
def root():
    return {"service": settings.app_name, "docs": "/docs", "ui": "/ui/"}


# 只发布构建产物，避免将源码和开发配置暴露在静态路由下。
_DIST = Path(__file__).resolve().parents[2] / "web" / "dist"
if (_DIST / "index.html").is_file():
    app.mount("/ui", StaticFiles(directory=str(_DIST), html=True), name="ui")
else:

    @app.get("/ui/", include_in_schema=False)
    def missing_frontend():
        return PlainTextResponse("前端尚未构建，请在 web 目录运行 pnpm build。", status_code=503)
