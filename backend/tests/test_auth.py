# -*- coding: utf-8 -*-
"""鉴权测试。

要守住的：
  none 模式本地能用（默认）
  apikey 模式没带 key / key 错 -> 拒绝
  apikey 模式 key 对 -> 拿到对应用户和被授权的集群
  jwt 模式还没接 -> 拒绝（宁可不放行）

跑法：cd backend && python tests/test_auth.py
"""

from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core.auth import AuthError, all_clusters, resolve  # noqa: E402
from app.core.config import get_settings  # noqa: E402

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


def set_mode(mode: str, keys: dict | None = None) -> None:
    os.environ["OPS_AUTH_MODE"] = mode
    os.environ["OPS_API_KEYS"] = json.dumps(keys or {})
    get_settings.cache_clear()


def expect_error(fn, label: str) -> None:
    try:
        fn()
        ck(label, False, "没有抛异常")
    except AuthError as exc:
        ck(label, True, str(exc))


def main() -> int:
    print("none 模式（本地开发）")
    set_mode("none")
    a = resolve("")
    ck("用户记为 local", a.user_id == "local", a.user_id)
    ck("拿到集群清单", a.clusters == all_clusters(), a.clusters)

    print("apikey 模式")
    set_mode("apikey", {"k-abc": {"user": "zhang", "clusters": ["demo-hot"]}})
    expect_error(lambda: resolve(""), "没带 key 被拒")
    expect_error(lambda: resolve("k-wrong"), "错误 key 被拒")
    a = resolve("k-abc")
    ck("正确 key 通过", a.user_id == "zhang", a.user_id)
    ck("只拿到被授权的集群", a.clusters == ["demo-hot"], a.clusters)
    ck(
        "不会拿到全部集群",
        len(a.clusters) < len(all_clusters()) or len(a.clusters) == 1,
        (a.clusters, all_clusters()),
    )

    print("配置异常")
    set_mode("apikey")
    os.environ["OPS_API_KEYS"] = "not-json"
    get_settings.cache_clear()
    expect_error(lambda: resolve("k-abc"), "密钥表格式错误被拒")

    print("jwt 模式（未接）")
    set_mode("jwt")
    expect_error(lambda: resolve("anything"), "未支持的鉴权模式被拒")

    # 还原，避免污染其他测试
    os.environ.pop("OPS_AUTH_MODE", None)
    os.environ.pop("OPS_API_KEYS", None)
    get_settings.cache_clear()

    print()
    print("共 " + str(OK + BAD) + " 项，通过 " + str(OK) + " 项，失败 " + str(BAD) + " 项")
    return 0 if BAD == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
