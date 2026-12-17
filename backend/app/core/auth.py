# -*- coding: utf-8 -*-
"""鉴权与授权。

请求身份决定可用集群。接口层和工具执行层分别验证权限。

三种模式，用 OPS_AUTH_MODE 切换：

  none    本地开发。不校验，用户记为 local，可用全部集群。
  apikey  内部系统对接。请求头 X-API-Key，密钥表在 OPS_API_KEYS（JSON）。
          每个 key 绑定 user 和 clusters，越权访问集群会被 ToolContext 拦住。
  jwt     仅预留模式名，未实现令牌签发与验证。

**授权的两处都要生效**：
  1. 接口层：没有合法身份直接 401，不进 Agent。
  2. 工具层：ToolContext.allowed_clusters 只放行该用户被授权的集群，
     模型就算编出一个集群名也查不到数据。
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field

from app.core.config import Settings, get_settings


class AuthError(Exception):
    """身份不合法。接口层转成 401，不要进 Agent 循环。"""


@dataclass
class AuthContext:
    user_id: str = "local"
    clusters: list[str] = field(default_factory=list)
    mode: str = "none"
    allowed_tools: frozenset[str] | None = None
    document_scope: str | None = None
    shared: bool = False
    actor: str = "local"
    permissions: frozenset[str] = frozenset()

    def tool_context(self, conversation_id: str = "", scope=None):
        from app.tools.base import ToolContext

        return ToolContext(
            allowed_clusters=set(self.clusters),
            user_id=self.user_id,
            conversation_id=conversation_id,
            allowed_tools=self.allowed_tools,
            document_scope=self.document_scope,
            shared=self.shared,
            scope=scope,
        )


def all_clusters() -> list[str]:
    """库里的集群清单。库不可用时返回空——宁可不放行。"""
    try:
        from sqlalchemy import select

        from app.store.models import Cluster
        from app.store.session import session_scope

        with session_scope() as s:
            return list(s.scalars(select(Cluster.name)).all())
    except Exception:  # noqa: BLE001
        return []


def _api_key_table(raw: str) -> dict:
    try:
        table = json.loads(raw or "{}")
    except ValueError:
        raise AuthError("服务端密钥表格式错误") from None
    if not isinstance(table, dict):
        raise AuthError("服务端密钥表格式错误")
    return table


def configuration_status(settings: Settings) -> str:
    mode = (settings.auth_mode or "none").lower()
    if mode == "none":
        return "invalid" if settings.shared_deployment else "local"
    if mode == "apikey":
        try:
            table = _api_key_table(settings.api_keys)
        except AuthError:
            return "invalid"
        for key, entry in table.items():
            if (
                not key
                or not isinstance(entry, dict)
                or not isinstance(entry.get("clusters", []), list)
            ):
                return "invalid"
            if settings.shared_deployment:
                scope = entry.get("document_scope")
                tools = entry.get("tools")
                user = entry.get("user")
                permissions = entry.get("permissions", [])
                if (
                    len(key) < 16
                    or not isinstance(user, str)
                    or not user.strip()
                    or any(
                        not isinstance(cluster, str) or not cluster
                        for cluster in entry.get("clusters", [])
                    )
                    or not isinstance(tools, list)
                    or any(not isinstance(name, str) for name in tools)
                    or not isinstance(permissions, list)
                    or any(not isinstance(name, str) for name in permissions)
                    or (
                        scope is not None
                        and (
                            not isinstance(scope, str)
                            or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", scope)
                        )
                    )
                ):
                    return "invalid"
        if table:
            return "configured"
    return "invalid"


def resolve(api_key: str) -> AuthContext:
    """根据请求头解析身份。api_key 为空表示没带。"""
    s = get_settings()
    mode = (s.auth_mode or "none").lower()
    shared = getattr(s, "shared_deployment", False)
    if shared and configuration_status(s) != "configured":
        raise AuthError("共享服务鉴权配置无效")

    if mode == "none":
        return AuthContext(user_id="local", clusters=all_clusters(), mode="none")

    if mode == "apikey":
        table = _api_key_table(s.api_keys)
        if not api_key:
            raise AuthError("缺少 X-API-Key 请求头")
        entry = table.get(api_key)
        if not isinstance(entry, dict):
            raise AuthError("无效的 API Key")
        clusters = [c for c in (entry.get("clusters") or []) if isinstance(c, str)]
        user = str(entry.get("user") or "unknown")
        if not shared:
            return AuthContext(user_id=user, clusters=clusters, mode="apikey", actor=user[:128])
        scope = entry.get("document_scope")
        global_tools = {name.strip() for name in s.shared_tools.split(",") if name.strip()}
        tools = global_tools.intersection(entry["tools"]) - {"web_search", "web_fetch"}
        if not scope or not s.rag_release_manifest:
            tools.discard("kb_search")
        # 相同用户换到更窄权限后，旧会话和幂等记录也遵循新的权限边界。
        identity = json.dumps(
            [user, sorted(set(clusters)), sorted(tools), scope], ensure_ascii=False
        )
        owner = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        return AuthContext(
            owner,
            clusters,
            mode,
            frozenset(tools),
            scope,
            True,
            user[:128],
            frozenset(entry.get("permissions", [])),
        )

    # jwt 模式还没接，直接拒绝比放行安全
    raise AuthError("暂不支持鉴权模式：" + mode)
