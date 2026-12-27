"""本地服务的访问防护。

服务只绑定一位使用者的电脑，没有登录。因此必须拒绝三类请求：
1. 其他网站的页面发来的请求（跨站读写）；
2. 把自己的域名解析到 127.0.0.1 的页面（DNS rebinding）；
3. 用 0.0.0.0 启动后，同一网络里其他设备的请求。

本文件在 park-studio 与 park-studio-ops 中内容相同，修改时请同步。
"""
from __future__ import annotations

import ipaddress
import os
from typing import Any
from urllib.parse import urlsplit

from starlette.responses import JSONResponse

_LOCAL_NAMES = {"localhost", "127.0.0.1", "::1"}


def _hostname(netloc: str) -> str:
    try:
        return (urlsplit(f"//{netloc}").hostname or "").lower()
    except ValueError:
        return ""


def _is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class LocalOnlyMiddleware:
    """token_paths 下的路由自己校验令牌，可供局域网设备访问；其余路由只允许本机同源访问。

    trusted_env 指定的环境变量可列出额外主机名（逗号分隔），供自带登录的反向代理使用。
    """

    def __init__(self, app: Any, *, trusted_env: str, token_paths: tuple[str, ...] = ()) -> None:
        self.app = app
        self.token_paths = token_paths
        self.trusted = {h.strip().lower() for h in os.environ.get(trusted_env, "").split(",") if h.strip()}

    def _reject_reason(self, scope: dict[str, Any]) -> str:
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        netloc = headers.get("host", "")
        host = _hostname(netloc)
        client = (scope.get("client") or ("", 0))[0]
        if host not in self.trusted and not (host in _LOCAL_NAMES and _is_loopback(client)):
            return "只允许在运行本服务的电脑上访问"
        origin = headers.get("origin", "")
        if origin:
            if urlsplit(origin).netloc.lower() != netloc.lower():
                return "已拒绝来自其他网站的请求"
        elif headers.get("sec-fetch-site", "") in ("cross-site", "same-site") and headers.get("sec-fetch-mode") != "navigate":
            return "已拒绝来自其他网站的请求"
        return ""

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] == "http" and not scope["path"].startswith(self.token_paths or ("\0",)):
            reason = self._reject_reason(scope)
            if reason:
                await JSONResponse({"detail": reason}, status_code=403)(scope, receive, send)
                return
        await self.app(scope, receive, send)
