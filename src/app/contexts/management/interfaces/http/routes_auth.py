"""管理端身份接口：账号密码登录、退出与当前身份。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Header, Request, Response

from app.contexts.management.domain.model.admin import AdminIdentity
from app.contexts.management.domain.service.permissions import (
    ROLE_LABEL,
    effective_permissions,
    normalize_role,
)
from app.contexts.management.interfaces.http.auth import require_admin, require_management_storage
from app.contexts.management.interfaces.http.schemas import (
    AdminLoginRequest,
    AdminLoginResponse,
    AdminProfile,
)
from app.shared.ratelimit import RateLimitExceededError

router = APIRouter(prefix="/auth", tags=["管理后台"])


def _client_key(request: Request) -> str:
    """登录限流用的客户端标识：取直连 IP，不信任可伪造的转发头。"""
    client = getattr(request, "client", None)
    return getattr(client, "host", "") or "unknown"


def _profile(identity: AdminIdentity) -> AdminProfile:
    return AdminProfile(
        admin_id=identity.admin_id,
        username=identity.username,
        role=normalize_role(identity.role),
        role_label=ROLE_LABEL,
        display_name=identity.display_name,
        permissions=list(effective_permissions(identity.role, identity.permissions)),
    )


@router.post(
    "/login",
    response_model=AdminLoginResponse,
    summary="管理人员登录",
    description="校验账号密码，签发服务端会话令牌；令牌只在本次响应中返回。",
    dependencies=[Depends(require_management_storage)],
)
def login(payload: AdminLoginRequest, request: Request) -> AdminLoginResponse:
    container = request.app.state.container
    # 登录失败频控（TC-069）：窗口内失败次数达到上限后直接 429，
    # 不再验密码——否则暴力尝试仍能持续消耗数据库与哈希开销。
    limiter = getattr(container, "login_limiter", None)
    key = _client_key(request)
    if limiter is not None and not limiter.allow(key):
        raise RateLimitExceededError()

    result = container.mgmt_login.execute(payload.username, payload.password)
    if limiter is not None:
        limiter.reset(key)  # 成功登录后失败计数归零
    return AdminLoginResponse(
        token=result.token,
        expires_at=result.expires_at,
        profile=_profile(result.identity),
    )


@router.post("/logout", status_code=204, summary="退出登录")
def logout(
    request: Request,
    identity: AdminIdentity = Depends(require_admin),
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
) -> Response:
    request.app.state.container.mgmt_logout.execute(x_admin_token or "", identity.username)
    return Response(status_code=204)


@router.get(
    "/me",
    response_model=AdminProfile,
    summary="当前管理身份",
    description="返回当前登录管理人员的信息，不返回令牌或任何敏感配置。",
)
def current_admin(identity: AdminIdentity = Depends(require_admin)) -> AdminProfile:
    return _profile(identity)
