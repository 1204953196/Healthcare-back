"""咨询侧访问控制：令牌校验 + 频率限制（TC-069 / P1-5）。

管理端一直是账号会话鉴权，咨询侧（会话与问答）此前完全没有认证，登录接口也
没有失败频控。这里补上两条最小可用的边界：

    令牌      `X-Consult-Token`，值来自 CONSULT_API_TOKENS；未开启要求时忽略
    限流      同一客户端 IP 在窗口内的请求次数；登录失败次数单独一条

为什么默认不强制令牌：本机 / 内网部署时前端没有账号体系，强制会直接打断
现有页面。公网部署把 `CONSULT_REQUIRE_AUTH` 打开即可，接口协议不变。
"""
from __future__ import annotations

from fastapi import Header, Request

from app.shared.ratelimit import ConsultTokenMissingError, RateLimitExceededError


def client_key(request: Request) -> str:
    """限流 / 登录计数用的客户端标识。取直连 IP，不信任可伪造的转发头。"""
    client = getattr(request, "client", None)
    host = getattr(client, "host", "") if client is not None else ""
    return host or "unknown"


def require_consult_access(
    request: Request,
    x_consult_token: str | None = Header(default=None, alias="X-Consult-Token"),
) -> None:
    """会话 / 问答接口的统一入口依赖。"""
    container = request.app.state.container
    security = container.settings.security

    limiter = getattr(container, "consult_limiter", None)
    if limiter is not None and not limiter.allow(client_key(request)):
        raise RateLimitExceededError()

    if not security.consult_require_auth:
        return

    tokens = frozenset(security.consult_tokens)
    if not x_consult_token or x_consult_token not in tokens:
        raise ConsultTokenMissingError()
