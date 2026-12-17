"""共享服务只向部署者明确配置的模型和遥测来源发送数据。"""

from urllib.parse import urlsplit


def _origin(value: str) -> tuple[str, str, int]:
    parts = urlsplit(value)
    host = parts.hostname
    if (
        not host
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
    ):
        raise ValueError("出口地址格式无效")
    if parts.scheme != "https" and not (
        parts.scheme == "http" and host in {"127.0.0.1", "::1", "localhost"}
    ):
        raise ValueError("出口需要 HTTPS。本机联调可使用回环 HTTP")
    return parts.scheme, host, parts.port or (443 if parts.scheme == "https" else 80)


def check_origin(url: str, allowed: str) -> None:
    if not allowed or urlsplit(allowed).path not in {"", "/"} or _origin(url) != _origin(allowed):
        raise ValueError("服务地址与允许的出口来源不符")
