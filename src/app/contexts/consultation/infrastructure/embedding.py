"""向量化模型（BGE-M3）。

只做一件事：把文本变成向量。进程内单例，第一次调用才加载模型——
加载要几秒、还要读 2G 权重，不能让服务启动就卡在这。

模型下载走 HF_ENDPOINT 指定的镜像（国内直连 huggingface.co 通常超时）。
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Sequence

from app.config import PROJECT_ROOT

logger = logging.getLogger(__name__)

# 没显式设置时默认用镜像，避免首次使用卡死在下载
DEFAULT_ENDPOINT = "https://hf-mirror.com"


class EmbeddingModel:
    def __init__(self, model_name: str) -> None:
        self._model_name = model_name
        self._model = None
        self._dimension: int | None = None

    @property
    def dimension(self) -> int:
        """向量维度。没加载过模型时先加载。"""
        if self._dimension is None:
            self._ensure_model()
        return self._dimension or 0

    def encode(self, texts: Sequence[str]) -> list[list[float]]:
        model = self._ensure_model()
        vectors = model.encode(
            list(texts),
            normalize_embeddings=True,  # 归一化后用余弦距离即可
            batch_size=8,
            show_progress_bar=False,
        )
        return [vector.tolist() for vector in vectors]

    def encode_one(self, text: str) -> list[float]:
        return self.encode([text])[0]

    # ------------------------------------------------------------------ 内部
    def _ensure_model(self):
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
