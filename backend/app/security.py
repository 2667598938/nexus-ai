"""本地 API 访问控制（P2）。

威胁模型（本地单用户，P2 不上多用户）：
1. 局域网/本机其他进程直接打 127.0.0.1:8899 的 API；
2. 恶意网页用用户浏览器做 CSRF；
3. 证据包里泄露令牌与密钥。

做法：
- 令牌优先取 `NEXUS_API_TOKEN` 环境变量，否则生成到 `data/.api_token`（不出现在 URL、日志、git）。
- 所有 `/api/*`（除 `/api/health`）都要令牌，**读接口也一样**：消息、文件、调用详情、费用、SSE。
  只保护写操作等于把聊天记录和源码公开给本机任意进程。
- 浏览器同源访问：打开首页时下发 HttpOnly + SameSite=Strict 的会话 cookie（HMAC 签名，值不是明文令牌），
  前端不接触令牌，也不存在"公开接口发令牌"。
- 写方法校验 Origin/Host，挡住跨站请求。
- `NEXUS_AUTH=off` 仅供自动化测试使用，默认开启。
"""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import stat

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from .config import DATA_DIR

COOKIE_NAME = "nexus_session"
HEADER_NAME = "x-nexus-token"
PUBLIC_PATHS = {"/api/health"}
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1", "testserver"}


def auth_enabled() -> bool:
    return os.getenv("NEXUS_AUTH", "on").strip().lower() not in {"off", "0", "false"}


def api_token() -> str:
    tok = os.getenv("NEXUS_API_TOKEN", "").strip()
    if tok:
        return tok
    path = DATA_DIR / ".api_token"
    if path.exists():
        return path.read_text(encoding="utf-8").strip()
    tok = secrets.token_urlsafe(32)
    path.write_text(tok, encoding="utf-8")
    try:
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass
    os.environ["NEXUS_API_TOKEN"] = tok  # 同进程内保持一致
    return tok


def _sign(value: str) -> str:
    return hmac.new(api_token().encode(), value.encode(), hashlib.sha256).hexdigest()


def session_cookie() -> str:
    raw = "local-session"
    return f"{raw}.{_sign(raw)}"


def cookie_valid(value: str) -> bool:
    if not value or "." not in value:
        return False
    raw, sig = value.rsplit(".", 1)
    return hmac.compare_digest(sig, _sign(raw))


def _host_ok(host: str) -> bool:
    name = (host or "").split(":")[0]
    return name in LOCAL_HOSTS


def _origin_ok(origin: str) -> bool:
    if not origin:
        return True  # 同源非浏览器客户端不带 Origin
    from urllib.parse import urlparse
    u = urlparse(origin)
    return u.scheme in {"http", "https"} and (u.hostname or "") in LOCAL_HOSTS


class ApiAuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if not auth_enabled():
            return await call_next(request)

        path = request.url.path
        if path.startswith("/api") and path not in PUBLIC_PATHS:
            if request.method not in SAFE_METHODS:
                if not _origin_ok(request.headers.get("origin", "")):
                    return JSONResponse({"detail": "跨站请求被拒绝"}, status_code=403)
                if not _host_ok(request.headers.get("host", "")):
                    return JSONResponse({"detail": "Host 不被允许"}, status_code=403)
            header = request.headers.get(HEADER_NAME, "")
            cookie = request.cookies.get(COOKIE_NAME, "")
            if not (hmac.compare_digest(header, api_token()) or cookie_valid(cookie)):
                return JSONResponse(
                    {"detail": "未授权：需要有效的本地会话。请从 http://127.0.0.1:8899 打开工作台。"},
                    status_code=401,
                )

        response = await call_next(request)
        # 首页下发会话 cookie：浏览器不必知道令牌，前端也不存在"取令牌"接口
        if path == "/" and request.method == "GET" and not request.cookies.get(COOKIE_NAME):
            response.set_cookie(COOKIE_NAME, session_cookie(), httponly=True, samesite="strict",
                                max_age=7 * 24 * 3600, path="/")
        return response
