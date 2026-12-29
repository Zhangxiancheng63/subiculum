"""Embedding & unit-vector int8 quantization with process-level FastEmbed cache and test fakes."""

from __future__ import annotations

import hashlib
import threading
from pathlib import Path
from typing import Any, Protocol, Sequence, runtime_checkable

import numpy as np

from subiculum.errors import SubiculumError
from subiculum.retrieval.tokenizer import tokenize_cjk_bigrams, tokenize_jieba_and_idents

_EMBED_EXTRA_HINT = (
    "Optional semantic embedding dependency 'fastembed' is not installed. "
    'Install it with: pip install ".[embed]" (or "subiculum[all]"), '
    "or pass --embedder fake / set SUBICULUM_EMBEDDER=fake for zero-download smoke checks."
)


BGE_ZH_QUERY_INSTRUCTION = "为这个句子生成表示以用于检索相关文章："


def _supports_bge_zh_query_instruction(model_name: str) -> bool:
    low = model_name.strip().lower()
    return low.startswith("baai/bge-") and "-zh-v1.5" in low


def quantize_unit_int8(vec: np.ndarray | Sequence[float]) -> list[int]:
    """Global unit-vector linear quantization into int8 [-127, 127]."""
    arr = np.asarray(vec, dtype=np.float32)
    norm = float(np.linalg.norm(arr))
    unit = (arr / norm) if norm > 1e-12 else arr
    q = np.clip(np.round(unit * 127.0), -127, 127).astype(np.int8)
    return q.tolist()


def normalize_unit_float32(vec: np.ndarray | Sequence[float]) -> list[float]:
    arr = np.asarray(vec, dtype=np.float32)
    norm = float(np.linalg.norm(arr))
    unit = (arr / norm) if norm > 1e-12 else arr
    return unit.astype(np.float32).tolist()


@runtime_checkable
class EmbedderProtocol(Protocol):
    model_version: str
    dim: int

    def embed_documents(self, texts: list[str], *, batch_size: int = 64) -> list[np.ndarray]:
        ...

    def embed_query(self, query: str) -> np.ndarray:
        ...


class FakeEmbedder:
    """Deterministic lightweight hash-projection embedder for millisecond unit tests."""

    def __init__(self, *, dim: int = 512, model_version: str = "fake-hash-512-v1") -> None:
        self.dim = dim
        self.model_version = model_version

    def _encode(self, text: str) -> np.ndarray:
        vec = np.zeros(self.dim, dtype=np.float32)
        toks = tokenize_jieba_and_idents(text).split()
        grams = tokenize_cjk_bigrams(text).split()
        features = toks + grams
        if not features:
            features = [text.lower() or "_empty_"]
        for feat in features:
            digest = hashlib.blake2b(feat.encode("utf-8"), digest_size=8).digest()
            val = int.from_bytes(digest, "little")
            idx = val % self.dim
            sign = 1.0 if ((val >> 16) & 1) == 0 else -1.0
            vec[idx] += sign
        norm = float(np.linalg.norm(vec))
        if norm > 1e-12:
            vec /= norm
        return vec

    def embed_documents(self, texts: list[str], *, batch_size: int = 64) -> list[np.ndarray]:
        _ = batch_size
        return [self._encode(t) for t in texts]

    def embed_query(self, query: str) -> np.ndarray:
        return self._encode(query)


class Embedder:
    """Process-cached FastEmbed wrapper with lazy import and optional Cross-Encoder reranker."""

    _cache_lock = threading.Lock()
    _model_cache: dict[tuple[str, str], Any] = {}
    _reranker_cache: dict[tuple[str, str], Any] = {}

    def __init__(
        self,
        model_name: str = "BAAI/bge-small-zh-v1.5",
        cache_dir: Path | str = Path("model-cache"),
        *,
        dim: int = 512,
        rerank_model: str | None = None,
        warmup: bool = True,
        use_query_instruction: bool = False,
    ) -> None:
        self.model_name = model_name
        self.model_version = model_name
        self.cache_dir = Path(cache_dir)
        self.dim = dim
        self.rerank_model = rerank_model
        self.use_query_instruction = bool(use_query_instruction)
        self._fake: FakeEmbedder | None = (
            FakeEmbedder(dim=dim) if model_name.strip().lower() == "fake" else None
        )
        if self._fake is not None:
            self.model_version = self._fake.model_version
        self._embed_model: Any = None
        self._reranker: Any = None
        if warmup and self._fake is None:
            self._ensure_model()

    def _ensure_model(self) -> Any:
        if self._embed_model is not None:
            return self._embed_model
        key = (self.model_name, str(self.cache_dir.resolve()))
        with self._cache_lock:
            cached = self._model_cache.get(key)
            if cached is None:
                try:
                    from fastembed import TextEmbedding
                except ModuleNotFoundError as exc:
                    raise SubiculumError(
                        _EMBED_EXTRA_HINT,
                        code="ERR_EMBED_EXTRA_MISSING",
                        http_status=503,
                    ) from exc

                self.cache_dir.mkdir(parents=True, exist_ok=True)
                cached = TextEmbedding(
                    model_name=self.model_name,
                    cache_dir=str(self.cache_dir),
                    enable_cpu_mem_arena=False,
                )
                probe = next(cached.query_embed(["热身"]))
                self.dim = len(probe)
                self._model_cache[key] = cached
            else:
                probe = next(cached.query_embed(["热身"]))
                self.dim = len(probe)
            self._embed_model = cached
        return self._embed_model

    def _ensure_reranker(self) -> Any:
        if not self.rerank_model:
            return None
        if self._reranker is not None:
            return self._reranker
        key = (self.rerank_model, str(self.cache_dir.resolve()))
        with self._cache_lock:
            cached = self._reranker_cache.get(key)
            if cached is None:
                try:
                    from fastembed.rerank.cross_encoder import TextCrossEncoder
                except ModuleNotFoundError as exc:
                    raise SubiculumError(
                        _EMBED_EXTRA_HINT,
                        code="ERR_EMBED_EXTRA_MISSING",
                        http_status=503,
                    ) from exc

                self.cache_dir.mkdir(parents=True, exist_ok=True)
                cached = TextCrossEncoder(
                    model_name=self.rerank_model,
                    cache_dir=str(self.cache_dir),
                )
                _ = list(cached.rerank("热身", ["热身文档片段"]))
                self._reranker_cache[key] = cached
            self._reranker = cached
        return self._reranker

    def embed_documents(self, texts: list[str], *, batch_size: int = 64) -> list[np.ndarray]:
        if not texts:
            return []
        if self._fake is not None:
            return self._fake.embed_documents(texts, batch_size=batch_size)
        model = self._ensure_model()
        return [np.asarray(v, dtype=np.float32) for v in model.embed(texts, batch_size=batch_size)]

    def embed_query(self, query: str) -> np.ndarray:
        if self._fake is not None:
            return self._fake.embed_query(query)
        model = self._ensure_model()
        text = query
        if (
            self.use_query_instruction
            and _supports_bge_zh_query_instruction(self.model_name)
            and text
            and not text.startswith(BGE_ZH_QUERY_INSTRUCTION)
        ):
            text = f"{BGE_ZH_QUERY_INSTRUCTION}{text}"
        v = next(model.query_embed([text]))
        return np.asarray(v, dtype=np.float32)

    def rerank(self, query: str, passages: list[str]) -> list[float] | None:
        reranker = self._ensure_reranker()
        if reranker is None or not passages:
            return None
        return [float(s) for s in reranker.rerank(query, passages)]


__all__ = [
    "BGE_ZH_QUERY_INSTRUCTION",
    "quantize_unit_int8",
    "normalize_unit_float32",
    "EmbedderProtocol",
    "FakeEmbedder",
    "Embedder",
]
