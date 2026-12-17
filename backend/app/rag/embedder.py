# -*- coding: utf-8 -*-
"""稠密向量化（bge-m3）。

为什么是 bge-m3：
  - 1024 维、支持 8192 上下文，长切片不用再切
  - 中英混合效果好，我们的文档一半中文一半英文
  - 也能产出稀疏向量（这里没用，稀疏那一路交给 BM25）

归一化：bge 系列用余弦相似度。向量先 L2 归一化，之后内积就等于余弦，
省掉检索时的除法，也避免不同批次长度差异影响排序。
"""

from __future__ import annotations

from threading import Lock

import numpy as np

_MODELS = {}
_MODEL_LOCK = Lock()
# 见 _model() 里的说明：这个上限是性能护栏，不是精度取舍
MAX_SEQ_LENGTH = 1024


class Embedder:
    """懒加载的向量化器：进程里只加载一次模型。

    bge-m3 权重约 2.2GB，重复加载会让每次查询多等十几秒，
    因此按模型名、设备和离线设置复用已加载的实例。
    """

    def __init__(
        self,
        model_name: str = "BAAI/bge-m3",
        device: str = "auto",
        batch_size: int = 16,
        *,
        local_only: bool = False,
    ):
        self.model_name = model_name
        self.device = device
        self.batch_size = batch_size
        self.local_only = local_only

    def _model(self):
        key = (self.model_name, self.device, self.local_only)
        with _MODEL_LOCK:
            if key not in _MODELS:
                import torch
                from sentence_transformers import SentenceTransformer

                device = self.device
                if device == "auto":
                    device = "cuda" if torch.cuda.is_available() else "cpu"
                print("[embedder] loading " + self.model_name + " on " + device)
                model = SentenceTransformer(
                    self.model_name, device=device, local_files_only=self.local_only
                )
                # 必须设上限。bge-m3 号称支持 8192，但一条超长文本进批次后，
                # 整批都会被 padding 到那个长度——32 条 × 12813 token = 41 万 token，
                # 直接把 GPU 拖到几分钟不动。切片最长 1600 字约 400 token，
                # 1024 足够，且能把最坏情况锁死。
                model.max_seq_length = MAX_SEQ_LENGTH
                _MODELS[key] = model
            return _MODELS[key]

    def encode(self, texts: list[str], show_progress: bool = False) -> np.ndarray:
        if not texts:
            return np.zeros((0, 1024), dtype="float32")
        vecs = self._model().encode(
            texts,
            batch_size=self.batch_size,
            normalize_embeddings=True,
            show_progress_bar=show_progress,
            convert_to_numpy=True,
        )
        return vecs.astype("float32")

    def encode_one(self, text: str) -> np.ndarray:
        return self.encode([text])[0]
