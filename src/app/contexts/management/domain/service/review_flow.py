"""提交—审核—发布状态机。

状态：
    draft          编辑中（新建或撤回发布后）
    pending_review 已提交，待审核
    approved       已审核，待发布
    published      已发布（图谱中已有对应节点与关系）
    rejected       已驳回，可修改后重新提交

动作只允许按下面这张表流转，其他组合一律拒绝（ACC-028 非法写入拦截的写入侧）。
"""
from __future__ import annotations

TRANSITIONS: dict[tuple[str, str], str] = {
    ("submit", "draft"): "pending_review",
    ("submit", "rejected"): "pending_review",
    ("approve", "pending_review"): "approved",
    ("reject", "pending_review"): "rejected",
    ("publish", "approved"): "published",
    ("unpublish", "published"): "draft",
}

ACTIONS: tuple[str, ...] = ("submit", "approve", "reject", "publish", "unpublish")


def next_status(current: str, action: str) -> str:
    """返回动作后的状态；不允许的流转抛 ValueError。"""
    target = TRANSITIONS.get((action, current))
    if target is None:
        raise ValueError(f"状态 {current} 不支持动作 {action}")
    return target
