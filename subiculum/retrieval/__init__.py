"""Subiculum retrieval engine: Chinese/identifier tokenizer, chunker, embedder, and hybrid search."""

from __future__ import annotations

from subiculum.retrieval.chunker import chunk_atom, chunk_atom_text
from subiculum.retrieval.embedder import (
    Embedder,
    EmbedderProtocol,
    FakeEmbedder,
    normalize_unit_float32,
    quantize_unit_int8,
)
from subiculum.retrieval.search import (
    find_similar_candidates,
    hybrid_search,
    index_atom,
    is_hot_indexed,
    query_fts_zh,
    remove_atom_index,
    verify_vec_prefilter,
)
from subiculum.retrieval.tokenizer import (
    extract_query_terms,
    fts_quote,
    tokenize_cjk_bigrams,
    tokenize_jieba_and_idents,
)

__all__ = [
    "tokenize_jieba_and_idents",
    "tokenize_cjk_bigrams",
    "extract_query_terms",
    "fts_quote",
    "chunk_atom",
    "chunk_atom_text",
    "quantize_unit_int8",
    "normalize_unit_float32",
    "EmbedderProtocol",
    "FakeEmbedder",
    "Embedder",
    "is_hot_indexed",
    "verify_vec_prefilter",
    "remove_atom_index",
    "index_atom",
    "query_fts_zh",
    "hybrid_search",
    "find_similar_candidates",
]
