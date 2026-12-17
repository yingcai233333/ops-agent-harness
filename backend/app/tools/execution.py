"""查询与观测的标识，以及单轮相邻调用的重复控制。"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any


def _digest(value: Any) -> bytes:
    body = json.dumps(value, sort_keys=True, ensure_ascii=False, default=str, separators=(",", ":"))
    return hashlib.sha256(body.encode()).digest()


def observation_id(
    prefix: str, *, start: datetime, end: datetime, filters: dict, data: dict
) -> str:
    """前半段标识实际查询，末段标识这次返回的内容。相同内容允许复用编号，不复用查询结果。"""
    # 排名的旧相对窗口使用本机时间。显式窗口已在 resolve_time_window 拒绝无时区输入。
    query = [
        prefix,
        start.astimezone(timezone.utc).isoformat(),
        end.astimezone(timezone.utc).isoformat(),
        filters,
    ]
    query_id = _digest(query).hex()[:24]
    version = _digest(data).hex()[:24]
    return f"{prefix}:v2:{query_id}:{version}"


@dataclass
class RepeatGuard:
    # 每次 loop.run 新建一个实例，不能挂在共享的 Tool 注册表上。
    request: bytes | None = None
    observation: bytes | None = None
    matches: int = 0

    def record(self, key: bytes | None, reply: dict) -> None:
        # 失败、空结果、裁剪或另一个工具会中断连续计数。上一次失败不能充当证据。
        if not key or "code" in reply or reply.get("truncated") or not reply.get("data"):
            self.request, self.observation, self.matches = None, None, 0
            return
        observation = _digest(reply["data"])
        if key == self.request and observation == self.observation:
            self.matches += 1
        else:
            self.request, self.observation, self.matches = key, observation, 1


@dataclass
class Attempt:
    """只有进入工具函数之前才能标记 started。不能从一个错误码反推 SQL 是否已执行。"""

    guard: RepeatGuard
    key: bytes | None = None
    started: bool = False
    blocked_repeat: bool = False

    def repeats_fixed_read(self, name: str, args: dict) -> bool:
        start, end = args.get("start_at"), args.get("end_at")
        if not isinstance(start, datetime) or not isinstance(end, datetime):
            return False  # 相对窗口会随时钟移动，不能假设数据不变
        if start.utcoffset() is None or end.utcoffset() is None:
            return False
        normalized = args.copy()
        # 仅对登记为固定窗口读的工具启用。此时 minutes 是未使用的回退值。
        normalized.pop("minutes", None)
        normalized["start_at"] = start.astimezone(timezone.utc).isoformat()
        normalized["end_at"] = end.astimezone(timezone.utc).isoformat()
        self.key = _digest([name, normalized])
        self.blocked_repeat = self.key == self.guard.request and self.guard.matches >= 2
        return self.blocked_repeat

    def finish(self, reply: dict) -> str:
        if self.blocked_repeat:
            return "repeat_blocked"  # 连续第四次仍受限，直到改查其他证据或结束本轮
        self.guard.record(self.key, reply)
        if not self.started:
            return "rejected"
        return "failed" if "code" in reply else "succeeded"
