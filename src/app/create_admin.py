"""命令行维护管理人员账号。

用法（先执行 python -m app.initdb）：

    $env:PYTHONPATH = "$PWD\src"
    python -m app.create_admin --username admin --display-name "管理人员"
    python -m app.create_admin --username audit_user --reset-password

密码只在终端交互输入，不写命令行参数、不写配置文件、不进日志。
"""
from __future__ import annotations

import argparse
import getpass
import sys

from app.config import build_settings
from app.contexts.consultation.infrastructure.mysql_client import MySQLClient
from app.contexts.management.application.auth import CreateAdmin, ResetAdminPassword
from app.contexts.management.domain.port.admin import AdminRepository
from app.contexts.management.domain.service.password import validate_username
from app.contexts.management.domain.service.permissions import PERMISSION_KEYS
from app.contexts.management.infrastructure.admin_repository_mysql import (
    MySQLAdminRepository,
    MySQLAdminSessionRepository,
)
from app.contexts.management.infrastructure.audit_repository_mysql import MySQLAuditRepository
from app.shared.errors import AdminAccountExistsError, AdminLoginFailedError
from app.shared.logging import setup_logging


def _read_password() -> str:
    password = getpass.getpass("密码：")
    confirm = getpass.getpass("确认密码：")
    if password != confirm:
        raise ValueError("两次输入的密码不一致。")
    return password


def main() -> int:
    parser = argparse.ArgumentParser(description="创建或重置管理人员账号")
    parser.add_argument("--username", required=True, help="登录用户名，3~64 位")
    parser.add_argument("--display-name", default="", help="界面展示名，默认同用户名")
    parser.add_argument(
        "--permissions",
        default="",
        help="功能权限键，逗号分隔；不填默认全部权限",
    )
    parser.add_argument("--reset-password", action="store_true", help="重置已有账号密码")
    args = parser.parse_args()

    settings = build_settings()
    setup_logging(settings.log_level)
    if not settings.features.persistence or not settings.mysql.configured:
        print("账号体系需要启用 ENABLE_PERSISTENCE 并配置 MYSQL_PASSWORD。", file=sys.stderr)
        return 1

    client = MySQLClient(settings.mysql)
    admins: AdminRepository = MySQLAdminRepository(client)
    sessions = MySQLAdminSessionRepository(client)
    audit = MySQLAuditRepository(client)

    try:
        username = validate_username(args.username)
        password = _read_password()

        if args.reset_password:
            if admins.find_by_username(username) is None:
                print("用户名不存在。", file=sys.stderr)
                return 1
            admin = ResetAdminPassword(admins, sessions, audit).execute(username, password)
            print(f"已重置 {admin.username} 的密码，该账号的旧会话已全部失效。")
            return 0

        permissions = [
            item.strip() for item in args.permissions.split(",") if item.strip()
        ] or list(PERMISSION_KEYS)
        admin = CreateAdmin(admins, audit).execute(
            username,
            password,
            display_name=args.display_name,
            permissions=permissions,
        )
        print(f"已创建管理人员：{admin.username}（{admin.display_name}）")
        return 0
    except (ValueError, AdminAccountExistsError, AdminLoginFailedError) as exc:
        message = exc.user_message if isinstance(exc, AdminLoginFailedError) else str(exc)
        print(message, file=sys.stderr)
        return 1
    finally:
        client.close()


if __name__ == "__main__":
    sys.exit(main())
