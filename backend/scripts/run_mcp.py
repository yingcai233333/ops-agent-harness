# -*- coding: utf-8 -*-
"""MCP Server 入口（stdio 传输）。

在 backend 目录执行 python -m scripts.run_mcp。
stdio 的 stdout 是协议通道，由 MCP SDK 隔离工具日志。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.mcp.server import main  # noqa: E402

if __name__ == "__main__":
    main()
