"""本体注册表：节点标签与可维护属性的唯一事实来源（TC-074）。

改造前标签白名单硬编码在 knowledge.LABELS 里，新增「疫苗」这类实体只能改代码。
这里把「内置 7 类 + 后台注册的扩展类型」收进一个可持久化的注册表：

    内置类型   代码里定义，永远存在，不可删除
    扩展类型   管理端注册，写入 configs/ontology.json，重启后自动加载

为什么用 JSON 文件而不是 MySQL：这份数据是「本体定义」，和图谱结构同生命周期，
体量极小（几十条），跟着代码一起部署更直观；MySQL 只承担业务数据。写入用
临时文件 + 原子替换，避免进程中断留下半个文件。
"""
from __future__ import annotations

import json
import logging
import re
import threading
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

# 内置标签 → 可维护属性。与 consultation/infrastructure/neo4j_knowledge.py 的查询形状一致。
BUILTIN_LABELS: dict[str, tuple[str, ...]] = {
    "Disease": (
        "desc",
        "cause",
        "prevent",
        "cure_lasttime",
        "cure_way",
        "cure_prob",
        "easy_get",
    ),
    "Symptom": ("desc",),
    "Drug": ("desc",),
    "Food": ("desc",),
    "Check": ("desc",),
    "Department": ("desc",),
    "Producer": ("desc",),
}

# 内置类型的中文名，仅用于管理端展示
BUILTIN_DISPLAY_NAMES: dict[str, str] = {
    "Disease": "疾病",
    "Symptom": "症状",
    "Drug": "药品",
    "Food": "食品",
    "Check": "检查项目",
    "Department": "科室",
    "Producer": "药品厂商",
}

# Cypher 标签名：字母开头，字母/数字/下划线，长度 2~32。
_LABEL_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_]{1,31}$")
# 属性名：字母/下划线开头，字母/数字/下划线，长度 1~32。
_PROPERTY_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,31}$")
MAX_PROPERTIES_PER_LABEL = 8
MAX_DISPLAY_NAME = 32


@dataclass(frozen=True)
class OntologyLabel:
    label: str
    display_name: str
    properties: tuple[str, ...]
    builtin: bool = False

    def to_dict(self) -> dict:
        return {
            "label": self.label,
            "display_name": self.display_name,
            "properties": list(self.properties),
            "builtin": self.builtin,
        }


class OntologyRegistry:
    """节点类型注册表。线程安全的读多写少结构。"""

    def __init__(self, path: Path | None = None, *, extra: dict[str, tuple[str, ...]] | None = None) -> None:
        self._path = Path(path) if path else None
        self._lock = threading.Lock()
        self._labels: dict[str, OntologyLabel] = {}
        for label, props in BUILTIN_LABELS.items():
            self._labels[label] = OntologyLabel(
                label=label,
                display_name=BUILTIN_DISPLAY_NAMES.get(label, label),
                properties=tuple(props),
                builtin=True,
            )
        for label, props in (extra or {}).items():
            self._labels[label] = OntologyLabel(
                label=label, display_name=label, properties=tuple(props), builtin=False
            )
        self._load_file()

    # ------------------------------------------------------------------ 读
    def has(self, label: str) -> bool:
        with self._lock:
            return label in self._labels

    def labels(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._labels)

    def allowed_properties(self, label: str) -> tuple[str, ...]:
        with self._lock:
            item = self._labels.get(label)
            return item.properties if item else ()

    def describe(self) -> list[dict]:
        with self._lock:
            return [item.to_dict() for item in self._labels.values()]

    def custom_labels(self) -> tuple[str, ...]:
        """非内置标签。问答侧词典据此决定要不要多加载几类实体。"""
        with self._lock:
            return tuple(label for label, item in self._labels.items() if not item.builtin)

    # ------------------------------------------------------------------ 写
    def add(
        self,
        label: str,
        display_name: str = "",
        properties: tuple[str, ...] | list[str] | None = None,
    ) -> OntologyLabel:
        name = (label or "").strip()
        if not _LABEL_PATTERN.match(name):
            raise ValueError("类型标识只能由字母/数字/下划线组成，且以字母开头（2~32 位）")

        display = (display_name or "").strip() or name
        if len(display) > MAX_DISPLAY_NAME:
            raise ValueError(f"类型名称不能超过 {MAX_DISPLAY_NAME} 个字")

        props = tuple(dict.fromkeys(p.strip() for p in (properties or ("desc",)) if p and p.strip()))
        if not props:
            raise ValueError("至少保留一个可维护属性")
        if len(props) > MAX_PROPERTIES_PER_LABEL:
            raise ValueError(f"一个类型最多支持 {MAX_PROPERTIES_PER_LABEL} 个属性")
        for prop in props:
            if not _PROPERTY_PATTERN.match(prop):
                raise ValueError(f"属性名 {prop} 不合法（字母/下划线开头，字母/数字/下划线）")

        with self._lock:
            if name in self._labels:
                raise ValueError("该类型已存在")
            item = OntologyLabel(
                label=name, display_name=display, properties=props, builtin=False
            )
            self._labels[name] = item
            try:
                self._save_locked()
            except Exception:
                # 落盘失败就不生效：不能让「重启后消失」的类型悄悄可用
                self._labels.pop(name, None)
                raise
        logger.info("已注册知识类型：%s（属性：%s）", name, ",".join(props))
        return item

    # ------------------------------------------------------------------ 持久化
    def _load_file(self) -> None:
        if self._path is None or not self._path.exists():
            return
        try:
            payload = json.loads(self._path.read_text(encoding="utf-8") or "{}")
        except (OSError, ValueError):
            logger.warning("本体注册表文件无法解析，忽略扩展类型：%s", self._path)
            return

        for raw in payload.get("labels") or []:
            if not isinstance(raw, dict):
                continue
            label = str(raw.get("label") or "").strip()
            if not _LABEL_PATTERN.match(label) or label in self._labels:
                continue
            props = tuple(
                str(p).strip()
                for p in (raw.get("properties") or ["desc"])
                if _PROPERTY_PATTERN.match(str(p).strip())
            ) or ("desc",)
            self._labels[label] = OntologyLabel(
                label=label,
                display_name=str(raw.get("display_name") or label)[:MAX_DISPLAY_NAME],
                properties=props,
                builtin=False,
            )

    def _save_locked(self) -> None:
        if self._path is None:
            return
        payload = {
            "labels": [
                {
                    "label": item.label,
                    "display_name": item.display_name,
                    "properties": list(item.properties),
                }
                for item in self._labels.values()
                if not item.builtin
            ]
        }
        self._path.parent.mkdir(parents=True, exist_ok=True)
        temp = self._path.with_suffix(self._path.suffix + ".tmp")
        temp.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        temp.replace(self._path)


_default_registry: OntologyRegistry | None = None
_default_lock = threading.Lock()


def default_registry_path() -> Path:
    # 延迟导入，避免领域模型反向依赖配置模块的加载顺序
    from app.config import CONFIG_DIR

    return CONFIG_DIR / "ontology.json"


def get_default_registry() -> OntologyRegistry:
    """进程内默认注册表。新增类型后所有调用方立即可见。"""
    global _default_registry
    with _default_lock:
        if _default_registry is None:
            _default_registry = OntologyRegistry(default_registry_path())
        return _default_registry


def reset_default_registry(registry: OntologyRegistry | None = None) -> None:
    """测试用：替换默认注册表。"""
    global _default_registry
    with _default_lock:
        _default_registry = registry
