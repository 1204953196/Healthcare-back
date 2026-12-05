"""配置覆盖与审计端口。"""
from __future__ import annotations

from typing import Any, Protocol


class ConfigOverrideRepository(Protocol):
    def all(self) -> dict[str, str]:
        ...

    def get(self, key: str) -> str | None:
        ...

    def set(self, key: str, value: str, operator: str) -> None:
        ...


class AuditRepository(Protocol):
    def append(
        self,
        action: str,
        target_type: str = "",
        target_id: str = "",
        detail: dict[str, Any] | None = None,
        operator: str = "admin",
    ) -> None:
        ...

    def list(
        self,
        limit: int = 50,
        action: str = "",
        keyword: str = "",
        offset: int = 0,
    ) -> list[dict]:
        ...

    def count(self, action: str = "", keyword: str = "") -> int:
        ...
