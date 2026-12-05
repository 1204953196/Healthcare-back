"""性能改动的回归测试：断言复用次数，不依赖不稳定的墙钟时间。"""
from __future__ import annotations

from app.config import MySQLConfig, build_settings
from app.contexts.consultation.application.check_health import HealthReport
from app.contexts.consultation.infrastructure.embedding import EmbeddingModel
from app.contexts.consultation.infrastructure.mysql_client import MySQLClient
from app.contexts.management.application.operations import (
    ClearAnswerCache,
    ViewRuntimeStatus,
)
from app.contexts.management.infrastructure.document_repository_mysql import (
    MySQLDocumentRepository,
)


class FakeVector:
    def __init__(self, value: float) -> None:
        self.value = value

    def tolist(self) -> list[float]:
        return [self.value, self.value, self.value]


class FakeModel:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def encode(self, texts, **kwargs):
        self.calls.append(list(texts))
        return [FakeVector(float(index + 1)) for index, _ in enumerate(texts)]


def _embedding() -> tuple[EmbeddingModel, FakeModel]:
    model = EmbeddingModel("fake", cache_size=4)
    fake = FakeModel()
    model._model = fake
    model._dimension = 3
    return model, fake


def test_embedding_reuses_vectors_and_keeps_order():
    model, fake = _embedding()
    first = model.encode(["甲", "乙", "甲"])
    second = model.encode(["乙", "甲"])

    assert first == [[1.0] * 3, [2.0] * 3, [1.0] * 3]
    assert second == [[2.0] * 3, [1.0] * 3]
    assert fake.calls == [["甲", "乙"]]
    assert model.cache_size == 2


def test_embedding_lru_eviction():
    model, fake = _embedding()
    for text in ("a", "b", "c", "d"):
        model.encode_one(text)
    model.encode_one("a")  # a 变成最近使用
    model.encode_one("e")
    assert model.cache_size == 4
    assert fake.calls == [["a"], ["b"], ["c"], ["d"], ["e"]]
    model.encode_one("b")  # b 已被淘汰，需要重新编码
    assert fake.calls[-1] == ["b"]


class FakeCursor:
    def __init__(self, connection) -> None:
        self.connection = connection
        self.rows: list[dict] = []

    def __enter__(self):
        return self

    def __exit__(self, *args) -> None:
        return None

    def execute(self, sql, params=None):
        self.connection.executed.append((sql, params))
        if "boom" in sql:
            raise RuntimeError("bad sql")
        return 1

    def fetchall(self) -> list[dict]:
        return self.rows


class FakeConnection:
    def __init__(self) -> None:
        self.executed: list[tuple[str, object]] = []
        self.commits = 0
        self.rollbacks = 0
        self.closed = False

    def cursor(self):
        return FakeCursor(self)

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1

    def ping(self, reconnect=True) -> None:
        if self.closed:
            raise ConnectionError("closed")

    def close(self) -> None:
        self.closed = True


def _mysql(monkeypatch) -> tuple[MySQLClient, list[FakeConnection]]:
    connections: list[FakeConnection] = []

    def connect(**kwargs):
        connection = FakeConnection()
        connections.append(connection)
        return connection

    monkeypatch.setattr(
        "app.contexts.consultation.infrastructure.mysql_client.pymysql.connect", connect
    )
    return MySQLClient(MySQLConfig("127.0.0.1", 3306, "root", "pwd", "healthcare")), connections


def test_mysql_client_reuses_connection(monkeypatch):
    client, connections = _mysql(monkeypatch)
    for _ in range(5):
        client.query("SELECT 1")
    assert client.connections_created == 1
    assert len(connections) == 1
    assert connections[0].commits == 5


def test_mysql_client_rolls_back_and_reconnect_after_close(monkeypatch):
    client, connections = _mysql(monkeypatch)
    try:
        client.execute("boom")
    except RuntimeError:
        pass
    assert connections[0].rollbacks == 1
    assert client.connections_created == 1

    client.close()
    client.query("SELECT 1")
    assert client.connections_created == 2
    assert connections[0].closed is True


class FakeHealth:
    def __init__(self) -> None:
        self.calls = 0

    def execute(self) -> HealthReport:
        self.calls += 1
        return HealthReport("测试", "1", "test", "ok", [])


class FakeIndexer:
    def describe(self) -> dict:
        return {"version": "v1"}


class FakeCacheAdmin:
    def stats(self) -> dict:
        return {"enabled": False, "size": 0, "namespace": "ns"}


def test_runtime_status_caches_probes_and_invalidates():
    health = FakeHealth()
    status = ViewRuntimeStatus(health, FakeIndexer(), FakeCacheAdmin(), ttl_seconds=60)
    first = status.execute()
    second = status.execute()
    assert first == second
    assert health.calls == 1

    status.invalidate()
    status.execute()
    assert health.calls == 2


def test_runtime_status_ttl_zero_disables_cache():
    health = FakeHealth()
    status = ViewRuntimeStatus(health, FakeIndexer(), FakeCacheAdmin(), ttl_seconds=0)
    status.execute()
    status.execute()
    assert health.calls == 2


class MutableCacheAdmin:
    """清缓存后 size 会变化，用来验证运行总览是否同步刷新。"""

    def __init__(self) -> None:
        self._size = 2

    def clear(self) -> int:
        cleared = self._size
        self._size = 0
        return cleared

    def stats(self) -> dict:
        return {"enabled": True, "size": self._size, "namespace": "ns"}


class FakeAudit:
    def __init__(self) -> None:
        self.actions: list[str] = []

    def append(self, action, *args, **kwargs) -> None:
        self.actions.append(action)


def test_clear_cache_invalidates_runtime_status_cache():
    """清空重复问题缓存后，运行总览的 TTL 缓存必须立即失效，否则卡片仍显示旧条数。"""
    health = FakeHealth()
    cache_admin = MutableCacheAdmin()
    status = ViewRuntimeStatus(health, FakeIndexer(), cache_admin, ttl_seconds=60)

    assert status.execute()["cache"]["size"] == 2
    assert health.calls == 1

    clearer = ClearAnswerCache(
        cache_admin, FakeAudit(), on_cleared=status.invalidate
    )
    assert clearer.execute()["cleared"] == 2

    after = status.execute()
    assert after["cache"]["size"] == 0
    assert health.calls == 2  # 失效后重新探活，而不是命中 TTL 旧值


def test_clear_cache_without_callback_leaves_stale_status():
    """控制组：未挂失效回调时，紧接的读取仍命中 TTL 旧值，证明回调是同步关键。"""
    health = FakeHealth()
    cache_admin = MutableCacheAdmin()
    status = ViewRuntimeStatus(health, FakeIndexer(), cache_admin, ttl_seconds=60)

    assert status.execute()["cache"]["size"] == 2
    ClearAnswerCache(cache_admin, FakeAudit()).execute()  # 未传 on_cleared
    assert status.execute()["cache"]["size"] == 2  # 仍旧
    assert health.calls == 1


def test_document_metadata_batch_upsert_uses_one_statement(monkeypatch):
    statements: list[tuple[str, object]] = []

    class FakeMySQL:
        def execute(self, sql, params=None):
            statements.append((sql, params))
            return 2

    repository = MySQLDocumentRepository(FakeMySQL())
    repository.upsert_many(
        [
            {
                "filename": "a.pdf",
                "size_bytes": 10,
                "chunks": 5,
                "index_version": "v1",
            },
            {
                "filename": "b.pdf",
                "size_bytes": 20,
                "chunks": 6,
                "index_version": "v1",
            },
        ]
    )
    assert len(statements) == 1
    assert statements[0][0].count("(%s, %s, %s, %s, %s, %s, %s)") == 2
    assert len(statements[0][1]) == 14


def test_settings_exposes_runtime_status_ttl(monkeypatch):
    monkeypatch.setenv("ADMIN_RUNTIME_STATUS_TTL_SECONDS", "0")
    settings = build_settings()
    assert settings.management.runtime_status_ttl_seconds == 0.0


def test_pdf_chunks_cached_until_content_changes(tmp_path, monkeypatch):
    from app.contexts.consultation.infrastructure import pdf_loader

    pdf_loader.clear_chunk_cache()
    path = tmp_path / "a.pdf"
    path.write_bytes(b"%PDF fake")
    parsed: list[str] = []

    def fake_load(pdf_path, *, chunk_size, chunk_overlap):
        parsed.append(pdf_path.name)
        return [pdf_loader.TextChunk("文本", "a", 1, "doc", 0)]

    monkeypatch.setattr(pdf_loader, "_load_one", fake_load)

    assert len(pdf_loader.load_chunks(tmp_path)) == 1
    assert len(pdf_loader.load_chunks(tmp_path)) == 1
    assert parsed == ["a.pdf"]

    path.write_bytes(b"%PDF fake changed")
    pdf_loader.load_chunks(tmp_path)
    assert parsed == ["a.pdf", "a.pdf"]
    pdf_loader.clear_chunk_cache()
