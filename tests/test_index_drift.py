"""索引与语料目录的一致性检查。

防的是最隐蔽的一类故障：往 docs/ 放了一篇文献、忘了重新 ingest，
问答照常跑、健康检查全绿，但那个文件永远不会出现在检索结果里。
"""

from __future__ import annotations

from app.config import RagConfig
from app.contexts.consultation.infrastructure import milvus_retriever
from app.contexts.consultation.infrastructure.index_manifest import IndexManifest
from app.contexts.consultation.infrastructure.milvus_retriever import MilvusRetriever


def _retriever(manifest: IndexManifest | None) -> MilvusRetriever:
    config = RagConfig(
        embedding_model="test-model",
        milvus_uri="./unused.db",
        collection="test",
        top_k=4,
    )
    retriever = MilvusRetriever(config, embedding=None)  # 判重逻辑不碰向量模型
    retriever._manifest = manifest
    retriever._manifest_loaded = True
    return retriever


def _manifest(sources: list[str]) -> IndexManifest:
    return IndexManifest.build(
        embedding_model="test-model",
        chunk_size=400,
        chunk_overlap=80,
        chunks=10,
        documents=["文献"],
        sources=sources,
    )


def test_no_drift_when_docs_match_manifest(tmp_path, monkeypatch):
    (tmp_path / "甲.pdf").write_bytes(b"a")
    (tmp_path / "乙.pdf").write_bytes(b"b")
    monkeypatch.setattr(milvus_retriever, "DOCS_DIR", tmp_path)

    assert _retriever(_manifest(["甲.pdf", "乙.pdf"]))._document_drift() == ""


def test_new_pdf_in_docs_is_reported(tmp_path, monkeypatch):
    (tmp_path / "甲.pdf").write_bytes(b"a")
    (tmp_path / "新论文.pdf").write_bytes(b"b")
    monkeypatch.setattr(milvus_retriever, "DOCS_DIR", tmp_path)

    drift = _retriever(_manifest(["甲.pdf"]))._document_drift()

    assert "1 篇文献未入库" in drift
    assert "新论文.pdf" in drift
    assert "app.ingest" in drift


def test_removed_pdf_is_reported(tmp_path, monkeypatch):
    monkeypatch.setattr(milvus_retriever, "DOCS_DIR", tmp_path)

    drift = _retriever(_manifest(["已删除.pdf"]))._document_drift()

    assert "仍留在索引" in drift


def test_old_manifest_without_sources_is_silent(tmp_path, monkeypatch):
    """旧清单没有文件清单字段，不能因此天天报「有文献未入库」。"""
    (tmp_path / "甲.pdf").write_bytes(b"a")
    monkeypatch.setattr(milvus_retriever, "DOCS_DIR", tmp_path)

    assert _retriever(_manifest([]))._document_drift() == ""
