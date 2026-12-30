# Subiculum

[![CI](https://github.com/Zhangxiancheng63/subiculum/actions/workflows/ci.yml/badge.svg)](https://github.com/Zhangxiancheng63/subiculum/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/Zhangxiancheng63/subiculum?include_prereleases&label=release)](https://github.com/Zhangxiancheng63/subiculum/releases)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue)](pyproject.toml)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-green)](LICENSE)

**Offline-first local engineering memory for AI coding agents** — SQLite (`FTS5` + int8 `sqlite-vec`), hard per-project isolation, optional single-primary / read-replica `Outbox-First` sync, read-your-own-writes overlay crash recovery, explicit multi-branch CAS conflict resolution, and authorized subset snapshot rebuilding.

> **Status (`v0.2.2` Alpha, Pre-PyPI)**: Install from source or download verified wheel/sdist + `SHA256SUMS.txt` artifacts from [GitHub Releases](https://github.com/Zhangxiancheng63/subiculum/releases) (PyPI name `subiculum` checked unregistered as of 2026-12-30; note `subiculum.com` is an unrelated existing commercial product, so naming may be refined before PyPI publication).

[中文文档 (README.zh-CN.md)](README.zh-CN.md) · [Agent Skill (SKILL.md)](SKILL.md) · [中文 Skill](SKILL.zh-CN.md) · [Install Guide](AGENT_INSTALL.md) · [Positioning & Comparison ADR](docs/adr/comparison-mem0-zep-memos.md) · [Optional Sync Guide](docs/SYNC_SETUP.md) · [Security Policy](SECURITY.md) · [Contributing](CONTRIBUTING.md) · [Apache-2.0](LICENSE)

---

## Who Subiculum Is For (and Not For)

Subiculum is built for developers who use **multiple workstations and multiple AI coding agents** (Claude Code, Codex, Antigravity, or any CLI/MCP client) and refuse to let offline edits vanish, concurrent updates silently overwrite each other, or client projects bleed together.

**Use Subiculum when you want:**
- **Zero-daemon single-machine defaults** (CLI or `subiculum mcp-stdio`), or optional **offline-capable multi-device sync** (`subiculum[sync]`) over loopback / Tailnet (`100.64.0.0/10`).
- **Crash-safe `Outbox-First` queuing**: write while the primary is unreachable, kill the replica, delete derived overlay files, restart, rebuild overlay from `outbox.jsonl`, and catch up idempotently by `op_id`.
- **Explicit multi-branch CAS conflict resolution**: never silently merge concurrent edits with an LLM — `conflict_sets` / `conflict_members` preserve every branch until resolved with `expected_conflict_version`.
- **Hard project boundaries & subset snapshots**: SQLite composite FKs, `CHECK` constraints, and `INSERT`/`UPDATE` triggers block cross-project edges; replicas receive freshly rebuilt SQLite snapshots containing only authorized projects (verified at the raw DB byte level).
- **Strong Chinese/bilingual local retrieval** with zero LLM calls on the read/write path.

**Do NOT pick Subiculum if you need:**
- A **multi-user SaaS server** for mutually untrusted users sharing one OS account or HTTP endpoint (see [`SECURITY.md`](SECURITY.md)).
- The smallest possible single-machine install (zero-dependency Python or Go/Rust single-binary SQLite MCP peers are lighter if you never need multi-device sync or N-way conflicts).
- Automatic LLM fact extraction from raw chat streams (use Mem0 / Zep / Letta for that workload).

---

## 30-Second Quickstart (Source Install, Zero Daemon)

No Docker, no background daemon, no `config.toml`, and no open TCP ports required:

```bash
git clone https://github.com/Zhangxiancheng63/subiculum.git
cd subiculum

# Recommended: core CLI/MCP + local BGE semantic embeddings
uv tool install ".[embed]"    # or: pip install ".[embed]"

# Or ultra-light core (no fastembed/onnxruntime; use --embedder fake for smoke tests)
uv tool install .

# Or everything (semantic embeddings + multi-machine primary-replica sync)
uv tool install ".[all]"

# 1. Verify runtime health (no config file needed)
subiculum doctor --json

# 2. Write and search durable memory in the default project
subiculum write --project default --title "SQLite WAL tuning" --body "Use synchronous=NORMAL with busy_timeout" --tags "sqlite,perf" --json
subiculum search --project default --query "WAL synchronous busy_timeout" --json

# 3. Take a lossless online SQLite backup (all projects, history, conflicts, relations)
subiculum backup --to ./subiculum-backup.db --json
```

*(PyPI publishing is pending; use `uv tool install .` or `pip install -e .` today. Pass `--embedder fake` only for zero-download pipeline smoke tests — never treat fake embeddings as recall quality.)*

**Connect any MCP client with zero ports** by registering `subiculum mcp-stdio` (exposes 8 tools over JSON-RPC 2.0 incl. batch requests: `memory_search`, `memory_read`, `memory_write`, `memory_relations`, `memory_history`, `list_conflicts`, `resolve_conflict`, `memory_status`). On a `role = "replica"` node, direct local write CLI commands and `mcp-stdio` **fail closed** so writes never bypass `outbox.jsonl` — connect clients to `subiculum serve --role replica` instead.

---

## Public Benchmarks & Retrieval Ablations (Zero LLM Calls)

Every benchmark below uses **zero LLM API calls**. We deliberately separate **externally authored public IR benchmarks**, **sanitized real bilingual notes**, **public regression smoke tests**, and **competitor LLM-judged QA scores** so nothing is mixed apples-to-oranges.

### 1. Public IR Benchmarks: BEIR `SciFact` & BEIR `NFCorpus` (Full Test Splits)

Reproducible via [`bench/run_public_benchmark.py`](bench/run_public_benchmark.py) (download BEIR `scifact.zip` / `nfcorpus.zip` from `public.ukp.informatik.tu-darmstadt.de/thakur/BEIR/datasets/` first) using `BAAI/bge-small-en-v1.5` (`dim=384`, `int8` quantized `sqlite-vec`, `chunk_max_chars=1800`, `chunk_overlap=200`, raw JSON saved in [`bench/results/`](bench/results/)). Fusion constants are inherited unchanged from Subiculum's defaults (never tuned on BEIR test sets).

#### BEIR `SciFact` (5,183 scientific abstracts, 300 test queries)

| System / Method | Hit@5 | Recall@5 | Recall@10 | **NDCG@10** | MRR@10 | p50 ms (CPU) |
|---|---:|---:|---:|---:|---:|---:|
| Zero-model `char_bigram` baseline | 15.00% | 14.61% | 16.28% | 12.67% | 0.1174 | 48.3 |
| Subiculum `FTS5-only` (`fts_en` porter BM25) | 77.33% | 74.93% | 79.28% | 67.80% | 0.6468 | 62.7 |
| Subiculum `Vector-only` (`int8` sqlite-vec) | 78.67% | 76.94% | 84.86% | 71.80% | 0.6806 | **39.8** |
| Subiculum `Naive RRF (k=60)` | 79.33% | 77.68% | 85.01% | 71.79% | 0.6820 | 104.3 |
| **Subiculum `Hybrid` (`hybrid_search`)** | **81.00%** | **79.43%** | **86.79%** | **73.85%** | **0.7016** | 103.8 |

*Official published `SciFact` references (`nDCG@10`, binary relevance so linear and exponential DCG coincide)*: BEIR paper **BM25** (Anserini) = `66.5%` · **`Contriever-msmarco`** = `67.7%` (unsupervised `Contriever` = `64.9%`) · **SPLADE** (`arXiv:2306.07471` Table 2) = `69.9%` · HuggingFace **`bge-small-en-v1.5` float32 model card** = `71.275%` (`Recall@10 = 83.62%`).

#### BEIR `NFCorpus` (3,633 biomedical docs, 323 test queries, `trec_eval` linear-gain `nDCG@10`)

| System / Method | Hit@5 | Recall@5 | Recall@10 | **NDCG@10** | MRR@10 | p50 ms (CPU) |
|---|---:|---:|---:|---:|---:|---:|
| Zero-model `char_bigram` baseline | 14.86% | 1.49% | 2.21% | 4.64% | 0.1018 | 17.0 |
| Subiculum `FTS5-only` (`fts_en` porter BM25) | 65.02% | 12.20% | 15.34% | 32.73% | 0.5365 | **7.1** |
| Subiculum `Vector-only` (`int8` sqlite-vec) | 64.71% | 13.17% | 16.26% | 34.13% | 0.5287 | 25.8 |
| Subiculum `Naive RRF (k=60)` | **69.35%** | 14.08% | **17.63%** | 36.13% | **0.5622** | 35.5 |
| **Subiculum `Hybrid` (`hybrid_search`)** | 68.73% | **14.18%** | 17.30% | **36.20%** | 0.5591 | 39.0 |

*Official published `NFCorpus` references (`nDCG@10`, `trec_eval` linear gain)*: BEIR paper **BM25** (Anserini) = `32.5%` · **`Contriever-msmarco`** = `32.8%` (unsupervised `Contriever` = `31.7%`) · HuggingFace **`bge-small-en-v1.5` float32 model card** = `34.305%` (`Recall@10 = 16.20%`) · **SPLADE** (`arXiv:2306.07471` Table 2) = `34.5%`. *(Both datasets were freshly indexed from scratch with `fts_profile="en_porter_unicode61+zh_dual"` and `reused_db=false`.)*

**Key engineering takeaways (no cherry-picking):**
1. **Native English `fts_en` (`porter unicode61` + stopword filter) closes the lexical gap and cuts latency 3.6–6.1×**: Pure English prose queries automatically route to a single SQLite `porter` BM25 query (`fts_en`), jumping `FTS5-only` from `54.08%` (`223.1 ms`) → **`67.80%` (`62.7 ms`)** on `SciFact` and `28.96%` (`43.5 ms`) → **`32.73%` (`7.1 ms`)** on `NFCorpus` — beating published BEIR BM25 (`66.5%` / `32.5%`) on both datasets while keeping `fts_zh` untouched for Chinese and code identifiers.
2. **Strong hybrid gains without test-set tuning**: On `SciFact`, `Subiculum Hybrid` hits **`73.85%` `nDCG@10` / `86.79%` `R@10`** (ahead of `Vector-only 71.80%`, `Naive RRF 71.79%`, `bge-small` float32 card `71.275%`, SPLADE `69.9%`, `Contriever-msmarco 67.7%`, and BM25 `66.5%`). On `NFCorpus`, Hybrid hits **`36.20%` `nDCG@10`** (ahead of `Vector-only 34.13%`, SPLADE `34.5%`, `bge-small` card `34.305%`, `Contriever-msmarco 32.8%`, and BM25 `32.5%`, and roughly tied with `Naive RRF 36.13%`, which edges Hybrid on `Hit@5` / `R@10` / `MRR@10`).
3. **Honest scope note**: Without a same-pipeline `float32` ablation (not yet run here), we do not claim `int8` is strictly lossless; `int8 sqlite-vec` simply tracks published `float32` model-card numbers closely (`71.80%` vs `71.275%`, `34.13%` vs `34.305%`). On `NFCorpus`, `Naive RRF` still edges Hybrid slightly on `Hit@5`/`R@10`/`MRR@10` (`69.35%`/`17.63%`/`0.5622` vs `68.73%`/`17.30%`/`0.5591`).

### 2. Why Chinese Semantic Hybrid Matters: Real Bilingual Engineering Notes (Sanitized Reference, Non-Public)

Measured offline on **723 active notes / 10,286 chunks** across 8 isolated projects with **131 real positive queries** (`DEV_28`: 25, `BLIND_50`: 46, `PARAPHRASE_60`: 60 colloquial rewrites; default `BAAI/bge-small-zh-v1.5` 512-dim `int8`, `138/138` zero cross-project leaks):

| Method | 131-Query **Recall@1** | 131-Query **Recall@5** | `PARAPHRASE_60` R@1 / R@5 / MRR | `DEV_28` R@1 / R@5 | `BLIND_50` R@1 / R@5 |
|---|---:|---:|---:|---:|---:|
| Zero-model `char_bigram` (incl. aliases/summary) | 49.62% (65/131) | 74.05% (97/131) | 31.67% / 66.67% / 0.4639 | 60.00% / 68.00% | 67.39% / 86.96% |
| `FTS5-only` | 61.07% (80/131) | 83.97% (110/131) | 55.00% / 85.00% / 0.6638 | 60.00% / 80.00% | 69.57% / 84.78% |
| `Vector-only` (`doc+chunk` max) | 68.70% (90/131) | 83.97% (110/131) | 76.67% / 91.67% / 0.8269 | 40.00% / 60.00% | 73.91% / 86.96% |
| `Naive RRF (k=60)` | 69.47% (91/131) | 86.26% (113/131) | 75.00% / 90.00% / 0.8121 | 48.00% / 80.00% | 73.91% / 84.78% |
| **Subiculum `Hybrid` (default)** | **75.57% (99/131)** | **91.60% (120/131)** | 75.00% / **95.00%** / 0.8081 | **72.00%** / **84.00%** | **78.26%** / **91.30%** |
| Subiculum `Hybrid (deep_rerank=True)` | 72.52% (95/131) | **93.89% (123/131)** | 71.67% / **95.00%** / 0.8039 | 68.00% / **88.00%** | 76.09% / **95.65%** |

*Notice the complementarity* (measured on the unchanged `fts_zh` path): `FTS5-only` rescues exact-identifier technical questions (`DEV_28`: `80%` vs `60%` Vector-only), while `Vector-only` rescues colloquial zero-overlap paraphrases (`PARAPHRASE_60`: `char_bigram` collapses to `31.67%` R@1, while `Vector-only` slightly edges Hybrid on `PARAPHRASE_60` R@1/MRR at `76.67% / 0.8269` vs `75.00% / 0.8081`). Across all 131 queries combined, `Subiculum Hybrid` leads overall R@1 and R@5 (`+14.5 pp` R@1 over `FTS5-only`, `+6.1 pp` R@1 over `Naive RRF`).

*(The separate 300-doc synthetic corpus in [`bench/corpus/`](bench/corpus/) is kept strictly as a CI regression smoke suite — its templated Chinese queries share wording with `aliases`, so plain FTS5 / `char_bigram` tie Hybrid on Recall@5 there and it is **not** cited as semantic accuracy proof.)*

### 3. Competitor Benchmark Landscape (Retrieval-Only vs. LLM-Judged QA)

**Important**: Do **not** compare 0-LLM retrieval `Recall@K` / `nDCG@10` directly against LLM-judged QA accuracy (`LoCoMo`, `LongMemEval-S` QA, `BEAM`), which varies heavily with reader LLM, judge LLM, and token budget.

| Category | System | Dataset / Mode | Published Score | LLM Calls / Context | Source |
|---|---|---|---|---|---|
| **Retrieval-only (0 LLM)** | **Subiculum v0.1.0** | BEIR `SciFact` / `NFCorpus` | `nDCG@10`: **73.85%** / **36.20%** (`FTS5-only`: `67.80%` / `32.73%`) | 0 LLM calls (`int8` SQLite + `fts_en` porter BM25) | This repo (`bench/results/`) |
| **Retrieval-only (0 LLM)** | `doobidoo/mcp-memory-service` | `LongMemEval-S` (session, 500q) | `R@5`: `86.0%` · `R@10`: `93.0%` · `nDCG@10`: `82.9%` | 0 LLM calls (`all-MiniLM-L6-v2`) | [GitHub BENCHMARKS.md](https://github.com/doobidoo/mcp-memory-service/blob/main/docs/BENCHMARKS.md) |
| **Retrieval-only (0 LLM)** | `xerj v1.0.0-rc.100` (via `mcp-memory-service`) | `xerj` 75q agent benchmark | `Hit@5`: `94.7%` semantic / `93.3%` hybrid (`Update`: `13.3%`) | 0 LLM calls (`all-MiniLM-L6-v2`) | [GitHub BENCHMARKS.md](https://github.com/doobidoo/mcp-memory-service/blob/main/docs/BENCHMARKS.md) |
| **LLM-judged QA (Vendor self-report)** | Mem0 Platform | `LongMemEval-S` / `LoCoMo` / `BEAM 1M` | `94.4%` / `92.5%` / `64.1%` | ~6.8k–7.0k tokens + LLM | [Mem0 Docs](http://docs.mem0.ai/core-concepts/memory-evaluation) |
| **LLM-judged QA (Vendor self-report)** | Zep | `LongMemEval-S` / `LoCoMo` | `90.2%` / `94.7%` | 4.4k–5.8k tokens + GPT-5.4 | [Zep Benchmarks](https://www.getzep.com/research/memory-benchmarks) |
| **LLM-judged QA (Vendor self-report)** | `mnemosyne-oss/mnemosyne` v3.0.0 | `BEAM 100K` | `65.2%` | Local SQLite + LLM reader | [GitHub README](https://github.com/mnemosyne-oss/mnemosyne) |
| **LLM-judged QA (Vendor self-report)** | Hindsight / Honcho / Supermemory | `LongMemEval-S` | `94.6%` / `90.4%` / `85.2%` (May) · `94.0%` (Nov) | Separate runs/models | [Leaderboard](https://aiagentmemory.org/articles/agent-memory-leaderboard/) · [SM May](https://supermemory.ai/research/longmembench/) · [SM Nov](https://supermemory.ai/research/runs/longmemeval/) |
| **LLM-judged QA (MemTensor harness)** | Mem0 / Zep-Graphiti / Letta / MemOS* / Hindsight / Supermemory | `OmniMemEval` `LongMemEval-S` | `56.0%` / `79.8%` / `77.7%` / `89.2%` / `72.2%` / `66.1%` | Standardized harness (856–117k tokens) | [OmniMemEval](https://github.com/MemTensor/OmniMemEval/blob/main/docs/user_memory/benchmark_results/longmemeval.md) |

*(\*Note: `OmniMemEval` is published by `MemTensor`, the same organization behind `MemOS`, so treat the `MemOS` row as affiliated rather than third-party independent.)*

*(Note: `bench/run_public_benchmark.py --dataset longmemeval-s` is included for anyone with GPU or overnight CPU to run `Subiculum` directly on the 500-question `LongMemEval-S` haystack; no `LongMemEval-S` score is claimed yet for Subiculum.)*

---

## Entry-Point Permission & Trust Matrix

| Entry Point | Role Allowed | Authz Boundary | Writes Allowed? |
|---|---|---|---|
| `subiculum search/read/relations/history/conflicts` | `primary` or `replica` (local DB file) | OS user + `AuthzGuard` (`authorized_projects`) | Read-only |
| `subiculum write/resolve/project add/bump-epoch/import` | **`primary` only** (fails closed on `replica`) | OS user + `AuthzGuard` (admin ops for `project add`/`bump-epoch`/`import`) | Yes (primary SQLite) |
| `subiculum export` / `subiculum backup` | `primary` or `replica` (local DB file) | OS user (owner-level) | Read-only (`export` is flat & lossy; `backup` is lossless SQLite) |
| `subiculum mcp-stdio` | **`primary` only** (fails closed on `replica`) | OS process stdio + `AuthzGuard` | Yes (all 8 tools, JSON-RPC 2.0 + batches) |
| `subiculum serve --role primary\|replica` (`subiculum[sync]`) | `primary` or `replica` | Loopback `Host`/`Origin` check + `AuthzGuard` + optional Tailnet HMAC-SHA256 + persistent SQLite replay nonces | Yes (replica routes through `Outbox-First`) |
| `subiculum.hooks.context_hook` (optional) | Needs local HTTP MCP server | `150ms` target budget (not hard OS guarantee), fail-open, `<subiculum-untrusted-memory>` boundary escaping | Read-only |

---

## Known Limitations (Honest Alpha Disclosure)

- **Chinese-first defaults**: Default model (`BAAI/bge-small-zh-v1.5`), `jieba` tokenizer, and `chunk_atom_text(max_chars=350)` are tuned for Chinese engineering notes (~50 English words per chunk). For English bulk corpora, pass `model=BAAI/bge-small-en-v1.5` and `max_chars=1800` as shown in `bench/run_public_benchmark.py`.
- **Optional extras for slim installs**: Core `pip install .` ships only `PyYAML`, `jieba`, `numpy`, and `sqlite-vec`. Install `.[embed]` for `fastembed` (`onnxruntime` + BGE hybrid semantic recall), `.[sync]` for multi-machine `httpx`/`psutil` replication, or `.[all]` for both.
- **Flat export is not disaster recovery**: Always use `subiculum backup --to <file.db>` (plus `outbox.jsonl` / `local_overlay.json` on replicas) before uninstalling or upgrading.
- **No multi-user auth**: Treat each database as belonging to one trusted operator across their own devices.
- **Untrusted-memory escaping is defense-in-depth, not a silver bullet**: Agents consuming recalled notes must still require confirmation for sensitive actions.

---

## Repository Layout

- `subiculum/`: Core Python engine (config, SQLite storage, hybrid retrieval, `io_tools`, stdio & HTTP MCP, optional `Outbox-First` replication, CLI).
- `SKILL.md` / `SKILL.zh-CN.md`: Agent-first usage workflow and safety boundaries.
- `bench/`: `run_public_benchmark.py` (BEIR `SciFact` / `NFCorpus` / `LongMemEval-S`), raw JSON results in `bench/results/`, and synthetic CI regression suite (`run_benchmark.py`).
- `docs/`: Competitive ADR (`docs/adr/comparison-mem0-zep-memos.md`) and optional sync guide (`docs/SYNC_SETUP.md`).
- `scripts/`: Cross-platform security gate (`security_gate.py` — working tree, Git history, wheel/sdist scanning) + optional service scripts (`scripts/ops/`).
- `tests/`: Automated unit, isolation, conflict CAS, crash-recovery E2E, CLI, backup, and stdio MCP test suite.

## Development & Verification

```bash
pip install -e ".[dev,sync]"
ruff check subiculum tests bench scripts
pytest tests/ -v
python bench/run_benchmark.py --quick --embedder fake
python scripts/security_gate.py --check-history
```

## License

Apache License 2.0. See [LICENSE](LICENSE).
