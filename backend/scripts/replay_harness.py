"""录制隔离样本或离线重算窗口评分。无需模型密钥，不连接项目数据库。"""

from __future__ import annotations

import argparse
import asyncio
import json
from datetime import timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import create_engine, event

from app.agent import loop
from app.agent.scope import DiagnosisScope
from app.core.config import Settings
from app.eval.replay import WindowEvent, WindowReplay, compare
from app.store import session
from app.tools import ToolContext
from scripts.gen_mock_data import generate

CLUSTER = "demo-hot"


class FixedGateway:
    """每一步只提出一次排名查询，下一步验证回填 ID。最后停在工具层以便独立评分。"""

    def __init__(self, requests: list[dict]):
        self.requests = requests
        self.index = 0

    def get(self):
        return SimpleNamespace(chat=SimpleNamespace(completions=self))

    async def create(self, *, messages, **kwargs):
        if self.index and messages[-1].get("tool_call_id") != str(self.index):
            raise ValueError("工具回填 ID 错位")
        args = self.requests[self.index]
        self.index += 1
        function = SimpleNamespace(name="cm_metric_rank", arguments=json.dumps(args))
        call = SimpleNamespace(id=str(self.index), function=function)
        message = SimpleNamespace(content="", tool_calls=[call])
        return SimpleNamespace(
            choices=[SimpleNamespace(message=message, finish_reason="tool_calls")]
        )


async def record() -> WindowReplay:
    engine = create_engine("sqlite://")
    try:
        # 注入隔离的内存数据库和模型响应，不读取用户的工作库或调用真实网关。
        with (
            patch.object(session, "_engine", engine),
            patch.object(session, "_SessionLocal", None),
            patch.object(loop, "_ensure_tracing"),
            patch.object(
                loop,
                "get_settings",
                return_value=Settings(
                    _env_file=None,
                    llm_model="fixture",
                    llm_context_tokens=0,
                    llm_tokenizer_dir="",
                    llm_json_with_tools=True,
                    llm_request_max_bytes=65536,
                ),
            ),
        ):
            end = generate()["anchor"].astimezone() + timedelta(seconds=1)
            start = end - timedelta(hours=1)
            scope = DiagnosisScope(cluster=CLUSTER, start_at=start, end_at=end)
            exact = {"start_at": start.isoformat(), "end_at": end.isoformat()}
            day = {**exact, "start_at": (end - timedelta(days=1)).isoformat()}
            shifted = {
                "start_at": (start - timedelta(minutes=5)).isoformat(),
                "end_at": (end - timedelta(minutes=5)).isoformat(),
            }
            utc = {
                "start_at": start.astimezone(timezone.utc).isoformat(),
                "end_at": end.astimezone(timezone.utc).isoformat(),
            }
            cases = {
                "relative_limit": [{}],
                "relative_day": [{"minutes": 1440}],
                "absolute_limit": [exact],
                "absolute_day": [day],
                "extra_second": [{**exact, "start_at": (start - timedelta(seconds=1)).isoformat()}],
                "shifted": [shifted],
                "offset_zone": [utc],
                "unused_minutes": [{**exact, "minutes": 1440}],
                "locked_day": [day],
                "locked_relative_day": [{"minutes": 1440}],
                "locked_shift": [shifted],
                "locked_limit": [exact],
                "repeated": [exact, {**utc, "top_k": 5}, {**exact, "minutes": 120}],
            }
            counts = []

            @event.listens_for(engine, "before_cursor_execute")
            def count_select(conn, cursor, statement, parameters, context, many):
                if statement.lstrip().upper().startswith("SELECT"):
                    counts[-1] += 1

            async def emit(kind, payload):
                if kind == "tool_call":
                    counts.append(0)

            samples = {}
            for name, windows in cases.items():
                counts.clear()
                requests = [
                    {"cluster": CLUSTER, "metric": "memstore_size_mb", **args} for args in windows
                ]
                ctx = ToolContext(
                    allowed_clusters={CLUSTER}, scope=scope if name.startswith("locked_") else None
                )
                result = await loop.run(
                    "核对 HBase 指标排名",
                    ctx=ctx,
                    clusters=[CLUSTER],
                    emit=emit,
                    gateway=FixedGateway(requests),
                    max_steps=len(requests),
                )
                # 按调用逐一配对。实验只测工具阶段，不把 max_steps 计为诊断成功。
                samples[name] = [
                    WindowEvent.capture(call, anchor=end, selects=count)
                    for call, count in zip(result.trace, counts, strict=True)
                ]
            return WindowReplay(version=1, cases=samples)
    finally:
        engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--record", type=Path, help="写入新的脱敏样本文件")
    source.add_argument("--replay", type=Path, help="只读取样本并复查判定")
    args = parser.parse_args()
    try:
        if args.record:
            batch = asyncio.run(record())
            with args.record.open("x", encoding="utf-8") as output:
                output.write(batch.model_dump_json(indent=2))
        else:
            batch = WindowReplay.model_validate_json(args.replay.read_bytes())
        report = compare(batch)
    except FileExistsError:
        parser.error("输出文件已存在，请换一个新文件名或改用 --replay")
    except (ValueError, OSError, OverflowError) as exc:
        parser.error(f"样本文件格式、版本或路径无效（{type(exc).__name__}）")
    print(json.dumps(report, ensure_ascii=False))
    return int(report["passed"] != report["total"])


if __name__ == "__main__":
    raise SystemExit(main())
