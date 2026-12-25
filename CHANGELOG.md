# Changelog

All notable changes to Subiculum are documented in this file.

## [0.1.0] - 2026-12-24 (Alpha, Pre-PyPI)

### Added
- Zero-daemon single-machine CLI (`subiculum`) and stdio MCP server (`subiculum mcp-stdio`) exposing 8 tools (`memory_search`, `memory_read`, `memory_write`, `memory_relations`, `memory_history`, `list_conflicts`, `resolve_conflict`, `memory_status`).
- Safe online SQLite backup command (`subiculum backup --to <file.db>`).
- Optional `subiculum[sync]` single-primary / read-replica replication with `Outbox-First` offline queue, read-your-own-writes overlay recovery, authorized subset snapshots, immutable Windows snapshot rotation, and HMAC-SHA256 + persistent replay nonce auth.
- Multi-branch `conflict_sets` / `conflict_members` with optimistic CAS resolution (`expected_conflict_version`).
- Public reproducible retrieval benchmark runner `bench/run_public_benchmark.py` (BEIR `SciFact`, BEIR `NFCorpus`, `LongMemEval-S` retrieval-only with `char_bigram` / `FTS5-only` / `Vector-only` / `Naive RRF` / `Hybrid`, linear `trec_eval` `nDCG@10` gain) plus existing 4-way synthetic CI regression suite `bench/run_benchmark.py`.
- Cross-platform `scripts/security_gate.py` scanning working tree, Git history, and built wheels/sdists in CI.
- Community governance files (`CONTRIBUTING.md`, `SECURITY.md`, `CODE_OF_CONDUCT.md`, Issue/PR templates, English `SKILL.md` + `SKILL.zh-CN.md`).

### Fixed
- **Replica write safety**: CLI local write commands (`write`, `resolve`, `project add`, `import`, `bump-epoch`) and `mcp-stdio` now fail closed on replica configs or replica DBs instead of initializing a separate primary database.
- **Lossless backup vs export clarity**: `export` now explicitly reports `lossless: false`, `excluded_metadata`, and warns when exporting `conflicted` rows; `import` warns clearly that `conflicted` cannot be reconstructed from flat Markdown/JSONL. `AGENT_INSTALL.md` replaces destructive export-and-delete instructions with online SQLite backup.
- **MCP stdio robustness**: Added JSON-RPC 2.0 batch request handling and sanitized unexpected internal exception messages sent to clients.
- **Native English FTS5 profile (`fts_en`, `porter unicode61`)**: Added additive `fts_en` virtual table with English stopword filtering and code-identifier-aware routing so English prose runs in a single SQLite `porter` BM25 query without redundant `fts_zh` identifier scans (`SciFact` `FTS5-only` `54.08%` / `223.1 ms` -> `67.80%` / `62.7 ms`, `Hybrid` `69.95%` -> `73.85%`; `NFCorpus` `FTS5-only` `28.96%` / `43.5 ms` -> `32.73%` / `7.1 ms`, `Hybrid` `34.73%` -> `36.20%`). Pre-upgrade DBs fall back cleanly to stopword-filtered `fts_zh`.
- **Cleanups**: Removed unused `apply_git_import_op` from top-level `subiculum.replication` exports (kept internal for legacy `git_import_atom` sync-log replay) and removed stale `STATELESS_READONLY_TOOLS` constant.

### Known Limitations
- Default PyPI package publication is pending; install from source (`uv tool install .` or `pip install .`) until tagged release.
- Default tokenization (`jieba` for CJK), default embedding model (`BAAI/bge-small-zh-v1.5`), and default `chunk_atom_text(max_chars=350)` remain Chinese-first (~50 English words per chunk); English/public benchmarks explicitly select `BAAI/bge-small-en-v1.5` and `--chunk-max-chars 1800`.
- `bench/results/` stores freshly indexed BEIR `SciFact` (`nDCG@10`: `73.85%` Hybrid / `67.80%` `fts_en` BM25 / `71.80%` int8 Vector-only) and BEIR `NFCorpus` (`trec_eval` linear-gain `nDCG@10`: `36.20%` Hybrid / `32.73%` `fts_en` BM25 / `34.13%` int8 Vector-only) raw outputs; `LongMemEval-S` harness is ready but not yet executed end-to-end on CPU.
- Legacy `git_bridge_state` table remains in schema for backwards compatibility with earlier snapshots (no runtime write path).
