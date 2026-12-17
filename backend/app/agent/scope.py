"""调用者显式提供的诊断范围。权限始终另行检查。"""

from datetime import datetime, timedelta, timezone

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from app.infra import PROFILES, YARN


class DiagnosisScope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cluster: str = Field(min_length=1, max_length=128)
    tools: list[str] | None = Field(default=None, min_length=1, max_length=32)
    minutes: int | None = Field(default=None, ge=1, le=1440)
    start_at: AwareDatetime | None = None
    end_at: AwareDatetime | None = None
    service: str | None = Field(default=None, min_length=1, max_length=64)
    role: str | None = Field(default=None, min_length=1, max_length=128)
    queue: str | None = Field(default=None, min_length=1, max_length=128)
    metrics: list[str] | None = Field(default=None, min_length=1, max_length=8)

    @model_validator(mode="after")
    def validate_window(self):
        if (self.start_at is None) != (self.end_at is None):
            raise ValueError("必须同时提供 start_at 和 end_at")
        if self.start_at is not None:
            if self.minutes is not None or not timedelta(
                0
            ) < self.end_at - self.start_at <= timedelta(days=1):
                raise ValueError("绝对窗口须大于 0 且不超过一天，且不能与 minutes 同时提供")
        if self.queue is not None:
            if self.role is not None or self.service != YARN.service or self.start_at is None:
                raise ValueError("队列范围须指定 YARN-1 和绝对时间窗，不能同时指定角色")
            if not self.queue.strip() or self.queue != self.queue.strip():
                raise ValueError("队列名称不可为空或包含首尾空格")
        elif any(value is not None for value in (self.role, self.service, self.metrics)):
            if not self.role or not self.service or self.start_at is None:
                raise ValueError("角色范围须同时指定服务、角色和绝对时间窗")
        return self

    def freeze(self) -> "DiagnosisScope":
        if self.minutes is None:
            return self
        end = datetime.now(timezone.utc).replace(microsecond=0)
        return self.model_copy(
            update={
                "start_at": end - timedelta(minutes=self.minutes),
                "end_at": end,
                "minutes": None,
            }
        )

    @property
    def target(self) -> str | None:
        return self.queue or self.role

    def allows_target_tool(self, name: str) -> bool:
        """清单和实际执行复用同一规则。精查不得顺带带出未授权的其他指标。"""
        if self.target is None:
            return True
        if name == "cm_tsquery":
            return True
        profile = PROFILES.get(name)
        if profile is not None:
            if self.service != profile.service or (self.queue is not None) != (
                profile.entity_type == "QUEUE"
            ):
                return False
            return self.metrics is None or set(profile.metrics).issubset(self.metrics)
        # 调度器日志可能带有其他队列，不能把队列当作写日志的角色。
        return self.role is not None and name in {"log_summary", "query_logs"}

    def accepts(
        self, arguments: dict, *, windowed: bool, cluster_tool: bool, tool_name: str = ""
    ) -> bool:
        if cluster_tool and arguments.get("cluster") != self.cluster:
            return False
        # 绕过正常入口直接调用工具时，未冻结的相对范围不能退化成不限时间。
        if cluster_tool and self.minutes is not None:
            return False
        if self.start_at is None or not cluster_tool:
            return True
        if not windowed:
            return False
        if arguments.get("start_at") != self.start_at or arguments.get("end_at") != self.end_at:
            return False
        if self.target is None:
            return True
        if not self.allows_target_tool(tool_name):
            return False
        if tool_name in PROFILES:
            return arguments.get(PROFILES[tool_name].selector) == self.target
        if tool_name == "cm_tsquery":
            entity_type = "QUEUE" if self.queue else "ROLE"
            return (
                arguments.get("entity_type") == entity_type
                and arguments.get("entity_name") == self.target
                and (self.metrics is None or arguments.get("metric") in self.metrics)
            )
        return arguments.get("service") == self.service and arguments.get("role") == self.role
