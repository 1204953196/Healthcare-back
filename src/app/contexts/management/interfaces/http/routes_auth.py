"""管理端身份接口：账号密码登录、退出与当前身份。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Header, Request, Response

from app.contexts.management.domain.model.admin import AdminIdentity
from app.contexts.management.interfaces.http.auth import require_admin, require_management_storage
from app.contexts.management.interfaces.http.schemas import (
    AdminLoginRequest,
    AdminLoginResponse,
    AdminProfile,
)

router = APIRouter(prefix="/auth", tags=["管理后台"])


def _profile(identity: AdminIdentity) -> AdminProfile:
    return AdminProfile(
        username=identity.username,
        role=identity.role,
        display_name=identity.display_name,
    )


@router.post(
    "/login",
    response_model=AdminLoginResponse,
    summary="管理人员登录",
    description="校验账号密码，签发服务端会话令牌；令牌只在本次响应中返回。",
    dependencies=[Depends(require_management_storage)],
)
def login(payload: AdminLoginRequest, request: Request) -> AdminLoginResponse:
    result = request.app.state.container.mgmt_login.execute(payload.username, payload.password)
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
