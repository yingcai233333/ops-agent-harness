# -*- coding: utf-8 -*-
"""Cloudera Manager REST 客户端。

只做协议层：拼 URL、带 Basic Auth、解析 JSON、把 HTTP 错误转成有意义的异常。
**不做**业务判断（比如「这个服务是不是不健康」），那是工具层的事。

为什么手写而不引 SDK：CM 的 Python 生态没有官方 SDK，
而 REST 接口本身很规整（就是 JSON over HTTP），自己封一层反而更可控。
Java 那边有 cloudera-manager-api-swagger，但我们是 Python 服务。
"""

from __future__ import annotations

import ssl
from typing import Any
from urllib.parse import quote

import httpx


class CMError(RuntimeError):
    """CM 调用失败。带上状态码和响应片段，方便判断是权限、路径还是服务端问题。"""

    def __init__(self, status: int, message: str) -> None:
        self.status = status
        super().__init__(message)


class CMClient:
    def __init__(
        self,
        base_url: str,
        user: str,
        password: str,
        api_version: str = "v40",
        timeout: int = 30,
        ca_file: str = "",
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_version = api_version
        self._auth = (user, password)
        self._timeout = timeout
        self._tls = ssl.create_default_context(cafile=ca_file) if ca_file else True
        self._transport = transport

    @property
    def api_root(self) -> str:
        return self.base_url + "/api/" + self.api_version

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            auth=self._auth,
            timeout=self._timeout,
            verify=self._tls,
            trust_env=False,
            follow_redirects=False,
            transport=self._transport,
            headers={"Accept": "application/json"},
        )

    async def _get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        url = self.api_root + path
        async with self._client() as client:
            resp = await client.get(url, params=params)
        if not resp.is_success:
            raise CMError(
                resp.status_code,
                "CM HTTP " + str(resp.status_code),
            )
        return resp.json()

    # ---- 对外方法 ----
    async def version(self) -> str:
        """取 CM 自身版本。也是最轻量的连通性检查。"""
        data = await self._get("/cm/version")
        return str(data.get("version", ""))

    async def clusters(self) -> list[dict[str, Any]]:
        data = await self._get("/clusters")
        return data.get("items", [])

    async def services(self, cluster: str) -> list[dict[str, Any]]:
        data = await self._get("/clusters/" + quote(cluster, safe="") + "/services")
        return data.get("items", [])

    async def service(self, cluster: str, service: str) -> dict[str, Any]:
        return await self._get(
            "/clusters/" + quote(cluster, safe="") + "/services/" + quote(service, safe="")
        )

    async def roles(self, cluster: str, service: str) -> list[dict[str, Any]]:
        path = (
            "/clusters/"
            + quote(cluster, safe="")
            + "/services/"
            + quote(service, safe="")
            + "/roles"
        )
        data = await self._get(path)
        return data.get("items", [])

    async def timeseries(
        self, query: str, from_: str = "now-30m", to: str = "now"
    ) -> list[dict[str, Any]]:
        """查时序指标。

        query 是 CM 的 tsquery 语法，例如：
            select rpc_queue_len where category=ROLE and roleType=REGIONSERVER
        用相对时间（now-30m）而不是绝对时间，避免时区踩坑。
        """
        data = await self._get("/timeseries", params={"query": query, "from": from_, "to": to})
        return data.get("items", [])

    async def events(self, cluster: str, minutes: int = 30) -> list[dict[str, Any]]:
        data = await self._get(
            "/events",
            params={
                "query": "cluster==" + cluster,
                "from": "now-" + str(minutes) + "m",
                "to": "now",
            },
        )
        return data.get("items", [])
