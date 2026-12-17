"""控制每次发给模型的请求体大小。"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

# 直接调用 fit_request 的旧入口默认沿用 CDP 规则。其它领域可注入自己的裁剪方法。
from app.agent.cdp_compaction import compact_tool_message as _compact_tool_message
from app.agent.turn import tool_content as tool_content  # 兼容原有导入


class ContextLimitExceeded(Exception):
    """必需的消息和工具信息超出本地预算。"""


def _json_bytes(value: Any) -> int:
    # tool.content 本身已经是 JSON 字符串。发送整份请求时，其中的引号还要转义一次。
    serialized = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return len(serialized.encode("utf-8"))


@lru_cache(maxsize=2)
def load_tokenizer(directory: str):
    from transformers import AutoTokenizer

    if not Path(directory).is_dir():
        raise ValueError("tokenizer 目录不存在")
    tokenizer = AutoTokenizer.from_pretrained(
        directory, local_files_only=True, trust_remote_code=False
    )
    if not tokenizer.chat_template:
        raise ValueError("tokenizer 缺少 chat_template")
    return tokenizer


def tokenizer_counter(directory: str) -> Callable[[dict], int]:
    if not directory:
        # 无匹配模板时保守地按 UTF-8 字节预留，网关增加的部分由 margin 吸收。
        return lambda request: _json_bytes(
            {
                "messages": request["messages"],
                "tools": request.get("tools", []),
            }
        )

    def count(request: dict) -> int:
        tokenizer = load_tokenizer(directory)
        options = {"add_generation_prompt": True, "tokenize": True, "return_dict": False}
        if request.get("tools"):
            options["tools"] = request["tools"]
        messages = []
        for message in request["messages"]:
            if not message.get("tool_calls"):
                messages.append(message)
                continue
            calls = []
            for call in message["tool_calls"]:
                function = dict(call["function"])
                arguments = function.get("arguments", {})
                if isinstance(arguments, str):
                    try:
                        decoded = json.loads(arguments)
                    except ValueError:
                        decoded = None
                    function["arguments"] = (
                        decoded if isinstance(decoded, dict) else {"raw_arguments": arguments}
                    )
                calls.append({**call, "function": function})
            # Chat Completions 用 JSON 字符串传参数，HF 模板需要对象。只转换计数副本。
            messages.append({**message, "tool_calls": calls})
        return len(tokenizer.apply_chat_template(messages, **options))

    return count


def fit_request(
    request: dict[str, Any],
    *,
    history_end: int,
    limit: int,
    token_limit: int | None = None,
    count_tokens: Callable[[dict], int] | None = None,
    compact_tool: Callable[..., dict] | None = None,
) -> int:
    """就地缩小 messages，返回裁剪后本轮 user 的位置。"""
    size = _json_bytes(request)

    def fits() -> bool:
        if size > limit:
            return False
        if token_limit is None or count_tokens is None:
            return True
        try:
            return count_tokens(request) <= token_limit
        except Exception as exc:
            raise ContextLimitExceeded(
                "无法计算配置的模型模板 token，请检查 tokenizer 和工具模板"
            ) from exc

    if fits():
        return history_end

    messages = request["messages"]
    while history_end > 1:
        # 下标 0 是系统提示，1 是最早的历史问题。找到下一个 user 或本轮问题，
        # 删除中间那组旧问答。history_end 随删除的条数前移，继续指向本轮问题。
        end = 2
        while end < history_end and messages[end]["role"] != "user":
            end += 1
        for message in messages[1:end]:
            # 每移除一个历史元素，JSON 数组也少一个分隔逗号。
            size -= _json_bytes(message) + 1
        del messages[1:end]
        history_end -= end - 1
        if fits():
            return history_end

    # 保留每组 assistant tool_calls 及全部 tool 回填，只改结果内容。
    compact_tool = compact_tool or _compact_tool_message
    for keep_excerpt in (True, False):
        for index in range(history_end, len(messages)):
            message = messages[index]
            if message["role"] != "tool":
                continue
            compact = compact_tool(message, keep_excerpt=keep_excerpt)
            if compact is message:
                continue
            saved = _json_bytes(message) - _json_bytes(compact)
            if saved > 0:
                messages[index] = compact
                size -= saved
                if fits():
                    return history_end

    if size <= limit:
        raise ContextLimitExceeded(
            f"当前消息和工具超出 {token_limit} 输入 token 预算。请缩小排查范围。"
        )
    raise ContextLimitExceeded(
        f"本轮至少需要 {size} 字节，超过 {limit} 字节预算。请缩短问题或缩小排查范围。"
    )
