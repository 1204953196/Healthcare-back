"""向量化模型（BGE-M3）。

只做一件事：把文本变成向量。进程内单例，第一次调用才加载模型——
加载要几秒、还要读 2G 权重，不能让服务启动就卡在这。

重建文献索引时绝大多数切片内容没变，重复编码纯属浪费；这里按文本做一层
有上限的进程内缓存，命中后直接复用向量。模型或切片参数变化会改变文本本身，
不会读到旧向量。

模型下载走 HF_ENDPOINT 指定的镜像（国内直连 huggingface.co 通常超时）。
"""
from __future__ import annotations

import logging
import os
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Sequence

from app.config import PROJECT_ROOT

logger = logging.getLogger(__name__)

# 没显式设置时默认用镜像，避免首次使用卡死在下载
DEFAULT_ENDPOINT = "https://hf-mirror.com"
# 语料 1400 余块，4096 条足够覆盖一轮重建；按 LRU 淘汰，不会无限吃内存
DEFAULT_CACHE_SIZE = 4096


class EmbeddingModel:
    def __init__(self, model_name: str, cache_size: int = DEFAULT_CACHE_SIZE) -> None:
        self._model_name = model_name
        self._model = None
        self._dimension: int | None = None
        self._cache_size = max(0, int(cache_size))
        self._cache: OrderedDict[str, list[float]] = OrderedDict()
        self._cache_lock = threading.Lock()
        # 加载锁：启动预热线程和第一个真实请求可能同时到达。
        # 没有这把锁，两边会各加载一份模型——2G 权重读两次，内存直接翻倍。
        self._load_lock = threading.Lock()

    @property
    def dimension(self) -> int:
        """向量维度。没加载过模型时先加载。"""
        if self._dimension is None:
            self._ensure_model()
        return self._dimension or 0

    @property
    def cache_size(self) -> int:
        with self._cache_lock:
            return len(self._cache)

    def clear_cache(self) -> None:
        with self._cache_lock:
            self._cache.clear()

    def encode(self, texts: Sequence[str]) -> list[list[float]]:
        model = self._ensure_model()
        results: list[list[float] | None] = [None] * len(texts)
        pending: list[str] = []
        seen: set[str] = set()

        for index, text in enumerate(texts):
            cached = self._get_cached(text)
            if cached is not None:
                results[index] = cached
            elif text not in seen:
                seen.add(text)
                pending.append(text)

        if pending:
            vectors = model.encode(
                pending,
                normalize_embeddings=True,  # 归一化后用余弦距离即可
                batch_size=8,
                show_progress_bar=False,
            )
            encoded: dict[str, list[float]] = {}
            for text, vector in zip(pending, vectors):
                encoded[text] = vector.tolist()
                self._put_cached(text, encoded[text])
            for index, text in enumerate(texts):
                if results[index] is None:
                    results[index] = encoded[text]

        return [item for item in results if item is not None]

    def encode_one(self, text: str) -> list[float]:
        return self.encode([text])[0]

    # ------------------------------------------------------------------ 内部
    def _get_cached(self, text: str) -> list[float] | None:
        if self._cache_size == 0:
            return None
        with self._cache_lock:
            vector = self._cache.get(text)
            if vector is not None:
                self._cache.move_to_end(text)
            return vector

    def _put_cached(self, text: str, vector: list[float]) -> None:
        if self._cache_size == 0:
            return
        with self._cache_lock:
            self._cache[text] = vector
            self._cache.move_to_end(text)
            while len(self._cache) > self._cache_size:
                self._cache.popitem(last=False)

    def _ensure_model(self):
        if self._model is not None:
            return self._model

        with self._load_lock:
            # 双重检查：另一个线程可能在我们等锁的时候已经加载完了
            if self._model is not None:
                return self._model

            os.environ.setdefault("HF_ENDPOINT", DEFAULT_ENDPOINT)

            # 延迟 import：不开启文献检索时，不该把 torch 拉进内存
            from sentence_transformers import SentenceTransformer

            target = self._resolve_target()
            logger.info("正在加载向量模型：%s（首次需要下载，可能较慢）", target)
            self._model = SentenceTransformer(target)
            self._dimension = self._model.get_sentence_embedding_dimension()
            logger.info("向量模型加载完成，维度 %s", self._dimension)
            return self._model

    def _resolve_target(self) -> str:
        """配置里写的是本地目录就用目录，写的是 HuggingFace 名字就去下载。

        国内直连 huggingface.co 会卡死，所以模型权重通常提前下到 models/ 下，
        这里把相对路径按项目根目录解析，避免换个目录启动就找不到。
        """
        local = Path(self._model_name)
        if not local.is_absolute():
            local = PROJECT_ROOT / local
        return str(local) if local.exists() else self._model_name
