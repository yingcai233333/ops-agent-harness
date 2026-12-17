# -*- coding: utf-8 -*-
"""工具包。

import 本包就会完成所有工具的注册 —— 这是刻意的：
「定义即注册」意味着不存在「写了工具但忘了登记」的分支。
"""

from app.tools import base, registry  # noqa: F401
from app.tools.base import ToolContext, ToolResult, tool  # noqa: F401


def load_all() -> None:
    """加载所有工具模块，触发注册。import 顺序即注册顺序。"""
    from app.tools import (  # noqa: F401
        analysis_tools,
        cm_tools,
        deep_tools,
        extra_tools,
        infrastructure,
        kb_tool,
        web_tools,
    )


load_all()
