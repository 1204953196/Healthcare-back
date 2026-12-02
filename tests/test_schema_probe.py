"""表结构探针的单元测试。

这层最容易出错的地方是「不知道什么时候该报错」：MySQL 连得上但表没建，
以前健康检查是绿的、接口是 500。用假客户端把三种情况都钉住：
缺表、缺列、齐全。
"""

from __future__ import annotations

from app.contexts.consultation.infrastructure.probes import SchemaProbe


class FakeMySQL:
    def __init__(self, tables=(), columns=None, broken=False) -> None:
        self.configured = True
        self._tables = list(tables)
        self._columns = columns or {}
        self._broken = broken

    def query(self, sql: str, params=None):
        if self._broken:
            raise ConnectionError("connection refused")
        if "SHOW TABLES" in sql:
            return [{f"Tables_in_healthcare": name} for name in self._tables]
        table = params[0]
        return [{"name": column} for column in self._columns.get(table, ())]


COLUMNS = {"qa_answer_records": ("conversation_id", "turn_index", "interrupted")}


def test_missing_table_is_reported_with_action():
    probe = SchemaProbe(FakeMySQL(tables=("qa_answer_records",), columns=COLUMNS))
    status = probe.check()

    assert status.healthy is False
    assert "conversations" in status.detail
    # 报错要能直接指导下一步，而不是只说「不可用」
    assert "initdb" in status.detail


def test_missing_column_is_reported():
    probe = SchemaProbe(
        FakeMySQL(
            tables=("conversations", "qa_answer_records"),
            columns={"qa_answer_records": ("turn_index",)},
        )
    )
    status = probe.check()

    assert status.healthy is False
    assert "conversation_id" in status.detail
    assert "interrupted" in status.detail


def test_complete_schema_is_healthy():
    probe = SchemaProbe(
        FakeMySQL(tables=("conversations", "qa_answer_records"), columns=COLUMNS)
    )
    assert probe.check().healthy is True


def test_connection_failure_does_not_raise():
    status = SchemaProbe(FakeMySQL(broken=True)).check()
    assert status.healthy is False
    assert status.detail  # 有原因，不是空字符串
