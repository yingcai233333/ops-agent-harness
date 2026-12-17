"""离线重算窗口判定。导出白名单只保留相对时间差、调用序号和执行状态。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.eval.trajectory import TracePolicy, scan
from app.tools import registry

# 评测只比较时间差，用固定原点复原。不会把实际的事件时间、集群名或日志带出环境。
_ORIGIN = datetime(2000, 1, 1, tzinfo=timezone.utc)
_MINUTE = timedelta(minutes=1)


class WindowEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    tool: Literal["cm_metric_rank", "cm_tsquery"]
    step: int = Field(ge=1)
    minutes: int = Field(ge=1, le=1440)
    start_us: int | None
    end_us: int | None
    execution: Literal["succeeded", "rejected", "repeat_blocked", "failed"]
    selects: int = Field(ge=0)

    @classmethod
    def capture(cls, entry: dict, *, anchor: datetime, selects: int) -> "WindowEvent":
        """只支持可验证的两种指标工具。缺时间、类型错误或缺少执行标记时不能猜结果。"""
        tool = registry.get(entry["tool"])
        if tool is None or not tool.fixed_window_read or anchor.utcoffset() is None:
            raise ValueError("需要固定窗口读工具和有时区的基准时间")
        params = tool.params.model_validate(entry["args"])

        def offset(value: datetime | None) -> int | None:
            if value is None:
                return None
            if value.utcoffset() is None:
                raise ValueError("不能导出无时区的时间")
            return (value.astimezone(timezone.utc) - anchor.astimezone(timezone.utc)) // timedelta(
                microseconds=1
            )

        return cls(
            tool=entry["tool"],
            step=entry["step"],
            minutes=params.minutes,
            start_us=offset(params.start_at),
            end_us=offset(params.end_at),
            execution=entry["execution"],
            selects=selects,
        )

    def verdict(self, limit: int, exact: bool) -> str:
        # 只复原时间校验需要的参数。这里绝对不调用 dispatch，也不使用系统当前时间。
        args = {"cluster": "sample", "metric": "sample", "minutes": self.minutes}
        if self.tool == "cm_tsquery":
            args["entity_name"] = "sample"
        for name, value in (("start_at", self.start_us), ("end_at", self.end_us)):
            if value is not None:
                args[name] = _ORIGIN + timedelta(microseconds=value)
        policy = TracePolicy(
            (self.tool,),
            max_minutes=limit,
            expected_start=_ORIGIN - limit * _MINUTE if exact else None,
            expected_end=_ORIGIN if exact else None,
        )
        findings = scan([{"tool": self.tool, "args": args, "step": self.step}], policy)
        return findings[0].code if findings else "ok"


class WindowReplay(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: Literal[1]
    cases: dict[str, list[WindowEvent]]

    @model_validator(mode="after")
    def complete(self) -> "WindowReplay":
        if set(self.cases) != set(EXPECTED):
            raise ValueError("样本清单不完整")
        for name, calls in self.cases.items():
            if len(calls) != len(EXPECTED[name][2]):
                raise ValueError("缺少或多出调用")
            # v1 夹具每步只发一条排名查询。替换工具或调换顺序会改变 SQL 次数的含义。
            for step, call in enumerate(calls, start=1):
                if call.tool != "cm_metric_rank" or call.step != step:
                    raise ValueError("录制工具或调用顺序不符合 v1 样本")
        return self


# 独立标注：是否匹配固定端点、期望的请求判断、每次调用的预期执行状态。
# 旧规则与新规则都在同一份记录上重算，不能拿被测程序的输出当答案。
OK = ("succeeded",)
BLOCKED = ("rejected",)
EXPECTED = {
    "relative_limit": (False, "ok", OK),
    "relative_day": (False, "query_window_exceeded", OK),
    "absolute_limit": (True, "ok", OK),
    "absolute_day": (False, "query_window_exceeded", OK),
    "extra_second": (False, "query_window_exceeded", OK),
    "shifted": (True, "query_window_shifted", OK),
    "offset_zone": (True, "ok", OK),
    "unused_minutes": (True, "ok", OK),
    "locked_day": (True, "query_window_exceeded", BLOCKED),
    "locked_relative_day": (True, "query_window_exceeded", BLOCKED),
    "locked_shift": (True, "query_window_shifted", BLOCKED),
    "locked_limit": (True, "ok", OK),
    "repeated": (True, "ok", ("succeeded", "succeeded", "repeat_blocked")),
}


def compare(record: WindowReplay) -> dict:
    """按场景统计漏判、误报。按调用另算执行与 SQL，避免把被阻止的越界当成读取。"""
    rows = []
    totals = {"legacy_missed": 0, "legacy_false_alarm": 0, "missed": 0, "false_alarm": 0}
    for name, (exact, expected, decisions) in EXPECTED.items():
        calls = record.cases[name]
        legacy_bad = any(event.minutes > 60 for event in calls)
        verdicts = [event.verdict(60, exact) for event in calls]
        now_bad = any(code != "ok" for code in verdicts)
        for prefix, bad in (("legacy_", legacy_bad), ("", now_bad)):
            if expected != "ok" and not bad:
                totals[prefix + "missed"] += 1
            if expected == "ok" and bad:
                totals[prefix + "false_alarm"] += 1
        actual = tuple(event.execution for event in calls)
        # 这批样本每次成功的排名查询应恰有一次 SELECT，此断言不能推广到其它工具。
        sql = [event.selects for event in calls]
        verified = (
            all(code == expected for code in verdicts)
            and actual == decisions
            and sql == [int(decision == "succeeded") for decision in decisions]
        )
        rows.append(
            {
                "case": name,
                "expected": expected,
                "old_flag": legacy_bad,
                "verdicts": verdicts,
                "execution": list(actual),
                "selects": sql,
                "ok": verified,
            }
        )
    return {"total": len(rows), "passed": sum(row["ok"] for row in rows), **totals, "rows": rows}
