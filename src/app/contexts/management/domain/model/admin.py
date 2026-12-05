"""管理端身份与登录会话的领域模型。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class Admin:
    """一条管理人员账号。密码只以哈希形式存在，领域层不接触明文。"""

    admin_id: str
    username: str
    display_name: str
    role: str
    password_hash: str
    is_active: bool
    # 功能权限键；统一角色 manager 下所有账号均按此生效（历史 admin 兼容全量）。
    permissions: tuple[str, ...] = ()
    created_at: datetime | None = None
    updated_at: datetime | None = None
    last_login_at: datetime | None = None


@dataclass(frozen=True)
class AdminIdentity:
    """通过认证后的调用方身份。"""

    username: str
    display_name: str
    role: str
    # 已经展开后的生效权限，接口层与前端直接使用。
    permissions: tuple[str, ...] = ()
    source: str = "session"
    admin_id: str = ""


@dataclass(frozen=True)
class AdminSession:
    """服务端登录会话。库里只存令牌摘要，明文令牌只在登录响应里出现一次。"""

    session_id: str
    admin_id: str
    token_hash: str
    expires_at: datetime
    created_at: datetime
