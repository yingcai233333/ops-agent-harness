# -*- coding: utf-8 -*-
"""联网工具的安全测试。

三件事必须守住：

1. **SSRF**：内网、回环、链路本地、云元数据地址一律拒绝。
   域名要先解析再判断，否则用 `localhost.example.com` 指向 127.0.0.1 就能绕过。
2. **重定向绕过**：只在发起前校验主机名是不够的——
   一个公网 URL 302 到 http://127.0.0.1:8010 就进去了。
   所以必须逐跳校验（见 _safe_get）。
3. **协议白名单**：只允许 http/https，file:// 和 gopher:// 直接拒。

跑法：cd backend && python tests/test_web_safety.py
"""

from __future__ import annotations

import os
import socket
import sys
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.tools.web_tools import _is_private_host  # noqa: E402

OK = 0
BAD = 0


def ck(name: str, cond: bool, detail: str = "") -> None:
    global OK, BAD
    if cond:
        OK += 1
        print("  [PASS] " + name)
    else:
        BAD += 1
        print("  [FAIL] " + name + ("  <- " + str(detail)[:160]))


def resolve_fixture(host, port):
    # 保持主机名策略测试可离线复现，不将用例中的域名发往外部 DNS。
    records = {
        "localhost": "127.0.0.1",
        "fixture.example": "127.0.0.1",
        "metadata.google.internal": "169.254.169.254",
        "example.com": "93.184.216.34",
        "api.github.com": "93.184.216.34",
    }
    if host not in records:
        raise socket.gaierror
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (records[host], port))]


@patch("socket.getaddrinfo", resolve_fixture)
def main() -> int:
    print("必须拦截")
    for host in [
        "127.0.0.1",
        "localhost",
        "0.0.0.0",
        "::1",
        "10.1.2.3",
        "172.16.0.5",
        "192.168.1.1",
        "169.254.169.254",  # 云元数据
        "metadata.google.internal",  # GCP 元数据
        "fixture.example",
    ]:  # 解析到回环的域名
        ck(host + " 被判定为内网", _is_private_host(host), host)

    print("必须放行")
    for host in ["example.com", "api.github.com", "8.8.8.8"]:
        ck(host + " 判定为公网", not _is_private_host(host), host)

    print("边界")
    ck("空主机名按内网处理", _is_private_host(""), "空")
    ck("解析不到的域名按内网处理", _is_private_host("no-such-host-xyz-123.invalid"), "无效域名")

    print()
    print("共 " + str(OK + BAD) + " 项，通过 " + str(OK) + " 项，失败 " + str(BAD) + " 项")
    return 0 if BAD == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
