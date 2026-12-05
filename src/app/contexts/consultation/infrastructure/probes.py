"""依赖探针。

把「某个外部依赖现在能不能用」收敛成统一形状，健康检查用例只认这个形状。
任何异常都在这里被转成一句简短说明——接口响应里绝不会出现堆栈。
"""

from __future__ import annotations

import logging

import pymysql
from neo4j.exceptions import Neo4jError, ServiceUnavailable

from app.contexts.consultation.domain.port.health import DependencyStatus
from app.contexts.consultation.infrastructure.mysql_client import MySQLClient
from app.contexts.consultation.infrastructure.neo4j_client import Neo4jClient

logger = logging.getLogger(__name__)


def _reason(exc: Exception) -> str:
    """把技术异常翻译成一句话，只用于运维排查，不暴露细节。"""
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return "连接超时或被拒绝"
    if isinstance(exc, ServiceUnavailable):
        return "图数据库不可用"
    if isinstance(exc, Neo4jError):
        return "图数据库查询失败"
    if isinstance(exc, pymysql.err.OperationalError):
        return "数据库连接失败"
    return "依赖不可用"


class Neo4jProbe:
    name = "知识图谱(Neo4j)"

    def __init__(self, client: Neo4jClient) -> None:
        self._client = client

    def check(self) -> DependencyStatus:
        if not self._client.configured:
            return DependencyStatus(self.name, False, "未配置访问凭证")
        try:
            self._client.ping()
            return DependencyStatus(self.name, True)
        except Exception as exc:
            logger.warning("Neo4j 探活失败：%s", exc)
            return DependencyStatus(self.name, False, _reason(exc))


class MySQLProbe:
    name = "问答记录库(MySQL)"

    def __init__(self, client: MySQLClient) -> None:
        self._client = client

    def check(self) -> DependencyStatus:
        if not self._client.configured:
            return DependencyStatus(self.name, False, "未配置访问凭证")
        try:
            self._client.ping()
            return DependencyStatus(self.name, True)
        except Exception as exc:
            logger.warning("MySQL 探活失败：%s", exc)
            return DependencyStatus(self.name, False, _reason(exc))


# 表结构要求与 initdb 保持一致；这里单独写一份是为了让探针不依赖 CLI 模块。
REQUIRED_TABLES = (
    "conversations",
    "qa_answer_records",
    "management_admins",
    "management_admin_sessions",
    "management_knowledge_changes",
    "management_node_changes",
    "management_relation_changes",
    "management_documents",
    "management_config_overrides",
    "management_audit_logs",
)
REQUIRED_COLUMNS: dict[str, tuple[str, ...]] = {
    "qa_answer_records": (
        "conversation_id",
        "turn_index",
        "interrupted",
        "rag_trace_json",
        "grounding_json",
        "used_model",
    ),
}


class LLMProbe:
    """大模型状态探针。

    真正的可用性要发一次请求才能确认，但健康检查不能被 20 秒超时拖住，也不该
    每次刷新都产生调用费用。因此这里只读生成器的本地状态：是否配置、当前模型、
    熔断是否打开。熔断打开时说明连续失败已经发生，标成异常即可。
    """

    name = "大模型(DeepSeek)"

    def __init__(self, generator) -> None:
        self._generator = generator

    def check(self) -> DependencyStatus:
        status = getattr(self._generator, "status", None)
        if not callable(status):
            return DependencyStatus(self.name, True, "生成器未提供状态接口")
        try:
            info = status()
        except Exception:
            logger.warning("读取模型状态失败", exc_info=True)
            return DependencyStatus(self.name, False, "无法读取模型状态")

        if not info.get("configured"):
            return DependencyStatus(self.name, True, "未配置密钥，使用模板回答")
        if info.get("circuit_open"):
            return DependencyStatus(
                self.name,
                False,
                f"熔断中（连续失败 {info.get('failures', 0)} 次，模型={info.get('model', '')}）",
            )
        return DependencyStatus(
            self.name, True, f"模型={info.get('model', '')}，熔断关闭"
        )


class SchemaProbe:
    """表结构是否已经升级到当前版本。

    加这个探针的原因很具体：多轮改造新增了 conversations 表，老库没跑 initdb 时
    连接是通的、MySQL 探针是绿的，但会话列表接口直接 500，页面只能笼统报
    「服务暂时不可用」，排查要一路翻到后端日志。把表结构纳入健康检查后，
    同样的问题会精确落在「缺少表 conversations，请执行 python -m app.initdb」。
    """

    name = "表结构(MySQL)"

    def __init__(
        self,
        client: MySQLClient,
        tables: tuple[str, ...] = REQUIRED_TABLES,
        columns: dict[str, tuple[str, ...]] | None = None,
    ) -> None:
        self._client = client
        self._tables = tables
        self._columns = REQUIRED_COLUMNS if columns is None else columns

    def check(self) -> DependencyStatus:
        if not self._client.configured:
            return DependencyStatus(self.name, False, "未配置访问凭证")

        try:
            existing = {list(row.values())[0] for row in self._client.query("SHOW TABLES")}
        except Exception as exc:
            logger.warning("表结构检查失败：%s", exc)
            return DependencyStatus(self.name, False, _reason(exc))

        missing = [table for table in self._tables if table not in existing]
        if missing:
            return DependencyStatus(
                self.name, False, f"缺少表 {'、'.join(missing)}，请执行 python -m app.initdb"
            )

        absent: list[str] = []
        for table, wanted in self._columns.items():
            rows = self._client.query(
                "SELECT COLUMN_NAME AS name FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s",
                (table,),
            )
            present = {row["name"] for row in rows}
            absent.extend(f"{table}.{column}" for column in wanted if column not in present)
        if absent:
            return DependencyStatus(
                self.name, False, f"表结构未升级，缺列 {'、'.join(absent)}，请执行 python -m app.initdb"
            )
        return DependencyStatus(self.name, True)
