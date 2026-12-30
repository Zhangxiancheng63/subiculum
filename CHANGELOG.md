# Changelog

All notable changes to Subiculum are documented in this file.

## [0.2.2] - 2026-12-30 (Alpha Release Automation, Pre-PyPI)

### Added
- **Automated GitHub Release artifacts (`.github/workflows/release.yml`)**: builds wheel/sdist on `v*` tags (or manual `workflow_dispatch`), runs `scripts/security_gate.py --dist dist`, verifies the bare zero-extra wheel (`--version`, `doctor`, `ERR_EMBED_EXTRA_MISSING`, `--embedder fake`), generates `SHA256SUMS.txt`, and attaches verified artifacts to the GitHub Release using only official `actions/checkout@v7`, `actions/setup-python@v7`, and built-in `gh`.

### Fixed
- **Windows PowerShell guard test headroom**: raised `stop-subiculum.ps1` subprocess timeouts from `30s` to `60s` in `tests/test_cutover_readiness_hardening.py` to avoid false timeouts during cold PowerShell startup on loaded Windows hosts.

### Notes
- Verified `https://pypi.org/pypi/subiculum/json` returned `404` (unregistered) on 2026-12-30; `subiculum.com` remains an unrelated commercial product to review before any PyPI release.

## [0.2.1] - 2026-12-30 (Alpha Polish, Pre-PyPI)

### Added
- **CLI version flag**: `subiculum -V` / `subiculum --version` now prints `subiculum <version>` cleanly and exits `0`.
- **README status badges**: added CI workflow, release (incl. prereleases), Python 3.12+, and Apache-2.0 badges to `README.md` and `README.zh-CN.md`.

### Fixed
- **Slow-drip TCP test determinism**: added shared `drain_http_request()` helper in `tests/_fixtures.py` and updated raw TCP mock servers in `tests/test_cutover_readiness_hardening.py` (with thread `ready_ev` synchronization) and `tests/test_perf_observability.py` to drain full HTTP headers + `Content-Length` bodies before replying or closing, eliminating intermittent Linux `TCP RST` / `RemoteProtocolError` flakes.
- **CLI help & ADR freshness**: updated `subiculum serve` help text to clarify `subiculum[all]` (or `[sync]` with `embedding_model="fake"`), and added a v0.2.0 packaging update note to `docs/adr/comparison-mem0-zep-memos.md`.

## [0.2.0] - 2026-12-29 (Alpha, Slim Core Packaging, Pre-PyPI)

### Changed (Packaging)
- **Split `fastembed` out of default dependencies**: core `pip install .` now requires only `PyYAML`, `jieba`, `numpy`, and `sqlite-vec` (dramatically reducing install size by keeping `fastembed`/`onnxruntime` out of the base wheel).
- **Added optional extras**:
  - `subiculum[embed]`: installs `fastembed>=0.7.0` for local BGE semantic hybrid recall and optional cross-encoder reranking.
  - `subiculum[sync]`: unchanged (`httpx>=0.27.0`, `psutil>=6.0.0`).
  - `subiculum[all]`: convenience extra combining `embed` and `sync`.
- **`requirements.lock.txt`**: continues to pin the full `all` environment snapshot.
- **CI matrix**: `verify` jobs now install `.[dev,all]`, while `package-smoke` installs the bare wheel with **zero optional extras** (`embed` and `sync` both absent) to verify `doctor`, actionable `ERR_EMBED_EXTRA_MISSING` guidance, and `--embedder fake` round-trips.

### Added
- `subiculum doctor` now reports `optional_embed_available`, `optional_embed_missing`, and `optional_embed_packages` without failing core single-machine checks when `fastembed` is absent.
- `Embedder` raises structured `SubiculumError(code="ERR_EMBED_EXTRA_MISSING", http_status=503)` with clear install instructions (`pip install ".[embed]"`) when `fastembed` is not installed; `subiculum serve` checks for `fastembed` upfront (unless `embedding_model = "fake"`) before creating a database file.

## [0.1.1] - 2026-12-29 (Alpha Maintenance, Pre-PyPI)

### Fixed
- **Subset snapshot `tenant_group` & allowlist integrity**:
  - `replication/server.py`: copy `projects.tenant_group` into freshly rebuilt subset snapshots so tenant group metadata stays intact on replicas.
  - `replication/snapshot.py`: check `fts_en` in the empty-allowlist branch (zero authorized projects), require `chunks.atom_row_id == atoms.row_id`, and verify `fts_zh` / `fts_en` `atom_row_id` references against authorized `atoms(row_id, project_id)`.
- **Conflict member status preservation**:
  - `replication/conflicts.py` & `replication/sync_engine.py`: preserve `archived` / `superseded` branch statuses via internal `_origin_status` on conflict creation and restore the chosen branch's status on `choose_member` resolution without leaking `_origin_status` into persisted frontmatter.
- **Overlay English stopword parity & FTS5 rowid deletes**:
  - `retrieval/search.py`: filter `EN_STOPWORDS` (preserving code identifiers) in `_overlay_lexical_score()` to match `_query_fts_zh_with_tier()`, and resolve FTS `rowid` values before deleting from `fts_zh` / `fts_en` in `remove_atom_index()`.
- **HTTP MCP parity with stdio MCP**:
  - `mcp/server.py`: add JSON-RPC 2.0 batch request array handling (empty batch returns `-32600`, notification-only batch returns `202 Accepted`), enforce strict `id` type validation (rejecting booleans/objects/lists), and sanitize `ValueError` and unexpected exception messages returned to HTTP clients while logging details server-side.
- **Windows startup script quoting**:
  - `scripts/ops/windows/start-subiculum.ps1`: add `Format-WinArg` inside the generated runner script so `Start-Process -ArgumentList` quotes paths containing spaces, quotes, or trailing backslashes safely.

### Changed
- **CI modernization**: upgraded `actions/checkout` (`v4` → `v7`) and `actions/setup-python` (`v5` → `v7`) in `.github/workflows/ci.yml` to run natively on Node 24.
- **Sync setup documentation**: added an explicit peer secret pairing matrix to `docs/SYNC_SETUP.md` clarifying per-peer uniqueness and primary/replica key matching.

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
