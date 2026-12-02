"""检索端口（RAG 的 R）。

这里刻意不叫 LiteraturePort：检索是 RAG 的独立阶段，它检索的可以是文献、
可以是产品手册、也可以是企业制度——「文献」只是当前唯一的知识源，
不该固化进抽象里。

契约有三条硬要求：

1. **失败必须区分于空结果。**
   查不到返回 `RetrievalResult(chunks=())`，trace.executed=True；
   连接不上/模型加载失败，返回 trace.executed=False + degraded=True，
   并且**不要抛异常**——检索挂了不该让整个问答 500（ACC-025）。

2. **必须返回带 id 的块，而不是裸文本。**
   上下文组装要靠 chunk_id 去重、要靠 source/page 标注出处。

3. **必须暴露 index_version。**
   换索引之后缓存里的旧答案就失效了，缓存键得带上它，
   否则用户会拿到上一版知识的答案（stale RAG）。
"""

from __future__ import annotations

from typing import Protocol

from app.contexts.consultation.domain.model.retrieval import RetrievalQuery, RetrievalResult
from app.contexts.consultation.domain.port.health import DependencyStatus


class RetrieverPort(Protocol):
    name: str

    def check(self) -> DependencyStatus:
        """自己是死是活，供健康检查聚合。"""
        ...

    @property
    def index_version(self) -> str:
        """当前索引版本（模型 + 切片参数 + 文档集合的指纹）。"""
        ...

    def retrieve(self, query: RetrievalQuery) -> RetrievalResult:
        """按语义 + 词法召回知识块。永不抛异常，失败写进 trace。"""
        ...
