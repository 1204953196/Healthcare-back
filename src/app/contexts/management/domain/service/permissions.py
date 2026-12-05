"""管理端统一角色与功能权限。

需求 5.1 / 14.11 / 14.12 原本把管理职责分成「系统管理员 / 系统维护人员」两类。
平台落地时统一为一个「管理人员」角色：所有管理账号共用同一个登录入口和同一份
功能权限目录，能做什么只由 permissions 决定，不再存在按角色隐式放行的分支。

约定：
- 统一角色是 manager；历史数据里的 admin / maintainer 在读取时归一化展示；
- 历史 admin 账号在迁移完成前仍按旧语义拥有全部权限，避免升级瞬间把自己锁死；
- 新写入的账号一律是 manager，权限全部显式保存；
- permissions 里出现未知键时直接忽略，便于前端升级 / 回滚时不至于报错。
"""
from __future__ import annotations

from collections.abc import Iterable

ROLE_MANAGER = "manager"

# 仅供老库兼容与迁移识别，不再作为可分配角色。
LEGACY_ROLE_ADMIN = "admin"
LEGACY_ROLE_MAINTAINER = "maintainer"

ROLE_LABEL = "管理人员"

# (权限键, 名称, 说明)。顺序同时用于前端展示，改动时保持稳定。
PERMISSION_CATALOG: tuple[tuple[str, str, str], ...] = (
    ("overview", "运行总览", "查看服务健康状态、索引版本与缓存情况"),
    ("knowledge.nodes", "节点管理", "新建、审核、发布、删除知识图谱节点（删除会级联相关关系）"),
    ("knowledge.relations", "关系管理", "新建、审核、发布、删除知识图谱关系"),
    ("knowledge.graph", "图谱核对", "浏览并维护已发布的知识图谱"),
    ("documents", "文献管理", "上传、删除文献并重建检索索引"),
    ("config", "系统配置", "查看并修改白名单内的运行参数"),
    ("audit", "操作审计", "查看管理端操作留痕"),
    ("users", "用户管理", "新增、编辑、停用管理人员账号并配置功能权限"),
)

PERMISSION_KEYS: tuple[str, ...] = tuple(item[0] for item in PERMISSION_CATALOG)
PERMISSION_LABELS: dict[str, str] = {key: label for key, label, _ in PERMISSION_CATALOG}

PERMISSION_USERS = "users"


def normalize_permissions(values: Iterable[str] | None) -> tuple[str, ...]:
    """去重、去空白、只保留目录内的权限键，并保持目录顺序。"""
    if not values:
        return ()
    selected = {str(value).strip() for value in values if str(value).strip()}
    return tuple(key for key in PERMISSION_KEYS if key in selected)


def normalize_role(_value: str | None = None) -> str:
    """统一角色：无论历史值是 admin、maintainer 还是空，都归一化为 manager。"""
    return ROLE_MANAGER


def effective_permissions(
    role: str, permissions: Iterable[str] | None
) -> tuple[str, ...]:
    """账号最终生效的权限。

    历史 admin 账号在旧模型里隐含全部权限；迁移完成前继续维持这一语义，
    迁移后 role 变为 manager，权限完全由 permissions_json 决定。
    """
    if (role or "").strip().lower() == LEGACY_ROLE_ADMIN:
        return PERMISSION_KEYS
    return normalize_permissions(permissions)


def has_permission(
    role: str, permissions: Iterable[str] | None, permission: str
) -> bool:
    return permission in effective_permissions(role, permissions)
