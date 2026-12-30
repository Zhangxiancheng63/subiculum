# ADR: Positioning & Competitive Trade-offs — Subiculum vs Local SQLite MCP Peers & Memory Frameworks

- **Status**: Accepted (v0.1.0 Alpha)
- **Packaging Update (v0.2.0, 2026-12-29)**: `fastembed` (`onnxruntime`) has been split out of core dependencies into the optional `subiculum[embed]` extra (with `subiculum[all]` combining `embed` + `sync`). Base `pip install .` now pulls only `PyYAML`, `jieba`, `numpy`, and `sqlite-vec`.
- **Context**: Choosing the right scope and honest positioning for a local-first AI coding agent memory engine, comparing both **direct SQLite/MCP peers** and **larger memory frameworks**.

---

## Core Positioning

**Subiculum is a single-user, multi-project, multi-device local engineering memory store for AI coding agents** — built on Python 3.12 and SQLite (`FTS5` + int8 `sqlite-vec`), with offline `Outbox-First` replication, read-your-own-writes overlay recovery, explicit multi-branch CAS conflict resolution, and authorized subset snapshot rebuilding.

It is **not**:
- A multi-user SaaS server for mutually untrusted users sharing one OS account or HTTP endpoint.
- A zero-dependency single-binary CLI competing on minimal install footprint alone.
- An LLM-managed autonomous fact extractor (zero LLM calls execute inside Subiculum's core read/write path).

---

## 1. Direct Peers: Local-First SQLite / MCP Memory Engines

Subiculum's actual competitors are local-first MCP memory tools developers can run without Docker:

| Project | Stack / Install Cost | Primary Focus | Offline Multi-Device Sync | Explicit N-Way CAS Conflicts | Authorized Subset Snapshots |
|---|---|---|---|---|---|
| **Subiculum (v0.1.0 Alpha)** | Python 3.12 + `sqlite-vec` + `fastembed` + `jieba` (heavier install) | Chinese/bilingual engineering notes, hard project boundaries, offline sync & conflict safety | Yes (`Outbox-First` + overlay rebuild + `VACUUM INTO` snapshots + HMAC/SQLite nonce) | Yes (`conflict_sets` / `conflict_members` + `expected_conflict_version`) | Yes (rebuilt independent SQLite snapshot verified on disk) |
| **`mnemosyne-oss/mnemosyne`** | Pure Python, 1 dep / SQLite (~1.5k stars) | Zero-cloud universal memory with BEAM/LongMem evaluation | No built-in primary-replica sync | No | No |
| **`MnemosyneOS/mnemosyne`** | Pure Python, 0 core deps, SQLite | Drop-in 52 Mem0-compatible MCP tools | No | No | No |
| **`RMANOV/sqlite-memory-mcp`** | Python + SQLite WAL + FTS5/vector RRF | Coding-agent memory + tasks + sessions + bridge sync | Yes (bridge sync + gzip backup) | Different model | No |
| **`second-moment-ai/shmem`** | Go single binary + SQLite + FTS5 + in-process embeddings | Portable single-binary CLI-first + MCP memory | Optional sign-in sync | Different model | No |
| **`doobidoo/mcp-memory-service`** | Python + SQLite-Vec (`all-MiniLM-L6-v2` ONNX) | Local MCP memory with public LongMemEval-S / DevBench / xerj retrieval benchmarks | Optional sync modes | Dedup (`reject`/`supersede`) | No |
| **`Cipher208/a-memory`** | Python + SQLite + FTS5/binary hybrid | 4-tier memory, graph, envelope encryption for auth secrets | Local-only | No | No |
| **`Aeron/memlite-mcp`** | Rust + libSQL + `fastembed-rs` | Single-binary local MCP memory + CLI | Local-only | No | No |
| **`mnemocore`** | Python, 0 core deps, bitemporal SQLite | Bitemporal facts in one file | Local-only | Temporal model | No |

*Takeaway*: If you want the lightest single-machine install, zero-dependency Python or Go/Rust single-binary peers win easily. Subiculum's real differentiation is **offline multi-device consistency, explicit multi-branch conflict resolution, authorized subset snapshot rebuilding, and Windows immutable snapshot rotation**.

---

## 2. Broader Memory Frameworks (Different Workloads & Deployment Models)

| Dimension | Subiculum (v0.1.0 Alpha) | Mem0 | Zep / Graphiti | MemOS | Letta (`letta-code`) |
|---|---|---|---|---|---|
| **Goal & Scope** | Deterministic local knowledge/memory store; 0 LLM calls in core; agent owns workflow via `SKILL.md`. | Drop-in SDK/API for automatic LLM fact extraction and personalization from chats. | Temporal knowledge graph tracking evolving entities and validity windows. | Memory OS (`MemCube` + `MemScheduler`) for multi-agent / multi-modal scheduling. | Stateful coding agent harness (`MemFS`) with self-edited prompt memory blocks and sleep-time consolidation. |
| **Storage** | Single SQLite file (dual-channel `FTS5` + int8 `sqlite-vec`). | Vector store + KV/entity store (cloud or self-hosted). | Graph DB + vector/lexical indexes. | Heterogeneous graph/vector/lexical/metadata stores. | Git-backed Markdown filesystem + prompt-resident blocks. |
| **Conflict Handling** | **Explicit, non-destructive** (`conflict_sets` + CAS). Never silently overwrites via LLM. | LLM reconciliation merges/updates facts automatically. | Temporal supersession edges with validity intervals. | Scheduler-governed lifecycle & provenance rollback. | Git commits, diffs, and worktree merges. |
| **Trust Boundary** | Single-user, multi-project (`personal`/`employer`/`client`), SQLite triggers, loopback HTTP MCP, optional Tailnet HMAC + SQLite nonces. | API keys + user/agent/run scoping. | Graph tenant / deployment boundary. | Multi-cube scheduling & governance. | Harness & Git repository boundary. |
| **When to Pick** | Multiple devices + multiple coding agents + offline edits + strict project boundaries. | Chat-stream fact extraction with minimal plumbing. | Temporal multi-hop entity reasoning. | Enterprise multi-agent / multi-modal orchestration. | Full stateful coding-agent runtime rather than a shared MCP backend. |

---

## 3. Why v0.1.0 Keeps Code Honest About Size & Scope

Earlier pre-release iterations bundled Git sync (`git_bridge/`, 1,982 lines), legacy vault migrations (`migration/`, 1,161 lines), mutating client config installers (`init_cmd.py`, 697 lines), and static templates (61 lines) — **3,840 lines of peripheral Python code** removed before v0.1.0, reducing total runtime Python from 20,943 lines to ~18,883 lines (~9.8% net reduction after adding standalone CLI, `io_tools.py`, and stdio MCP).

Subiculum is therefore **not** a "tiny micro-library" yet: replication, snapshots, conflicts, and recovery account for ~41.5% of the runtime code because those invariants are where naive SQLite memory tools break under crashes and concurrent edits.

- **Kernel owns determinism**: SQLite schema, project boundaries, triggers, hybrid search, revision history, deduplication, CAS conflict resolution, generic Markdown/JSONL I/O, and optional replication.
- **Agent owns workflow**: installing from source, registering CLI or `subiculum mcp-stdio`, converting Obsidian/Notion exports before `subiculum import`, and running Git commits outside the kernel.

---

## 4. Public Benchmark Discipline (No Apples-to-Oranges)

Two separate evaluation families exist in the agent-memory ecosystem and **must never be conflated**:

1. **Retrieval-only (0 LLM calls)** — measures whether the right source document/session lands in Top-K (`Recall@K`, `NDCG@10`, `MRR@10`). Evaluated by `bench/run_public_benchmark.py` (BEIR `SciFact`, BEIR `NFCorpus`, `LongMemEval-S`) and peers like `doobidoo/mcp-memory-service`.
2. **End-to-end LLM-judged QA (`LoCoMo`, `LongMemEval-S` QA, `BEAM`)** — mixes retrieval quality with reader LLM capability, prompt budget, and judge LLM grading. Vendor self-reported scores often diverge sharply from unified-harness runs (e.g., on `MemTensor/OmniMemEval`, Mem0 cloud scored `56.0%` on LongMemEval-S with 856 tokens vs. `94.4%` self-reported with 6,787 tokens; note that `MemOS` is also published by `MemTensor`).

See [`README.md`](../../README.md) for the exact side-by-side tables and primary source links.
