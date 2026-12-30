# Subiculum

[![CI](https://github.com/Zhangxiancheng63/subiculum/actions/workflows/ci.yml/badge.svg)](https://github.com/Zhangxiancheng63/subiculum/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/Zhangxiancheng63/subiculum?include_prereleases&label=release)](https://github.com/Zhangxiancheng63/subiculum/releases)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue)](pyproject.toml)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-green)](LICENSE)

**面向 AI 编程助手的离线优先本地工程记忆库** —— 基于 SQLite（双通道 `FTS5` + int8 `sqlite-vec`），提供硬项目边界隔离、可选单主/只读副本 `Outbox-First` 离线同步、重启 `Overlay` 自动重建、多分支显式 `CAS` 冲突消解与授权子集快照重建。

> **状态说明（`v0.2.2` Alpha，尚未发布 PyPI）**：当前可从源码安装，或直接从 [GitHub Releases](https://github.com/Zhangxiancheng63/subiculum/releases) 下载通过安全门禁与零扩展烟测的 wheel/sdist 及 `SHA256SUMS.txt`（2026-12-30 核查 PyPI 上 `subiculum` 尚未注册；另提示 `subiculum.com` 已是无关商业产品，正式发包前可按需复核命名）。

[English README](README.md) · [中文 Skill (SKILL.zh-CN.md)](SKILL.zh-CN.md) · [English Skill](SKILL.md) · [安装与备份指南](AGENT_INSTALL.md) · [定位与竞品 ADR](docs/adr/comparison-mem0-zep-memos.md) · [可选多机同步](docs/SYNC_SETUP.md) · [安全政策](SECURITY.md) · [贡献指南](CONTRIBUTING.md) · [Apache-2.0](LICENSE)

---

## 定位：适合谁，不适合谁

Subiculum 不是又一个"装完就跑的零依赖单机笔记本"，也不是给互不信任的多用户共享的 SaaS 服务。它专门解决一类更硬的工程痛点：**同时在多台电脑、多个 AI 编程助手（Claude Code / Codex / Antigravity 等）之间共享工程记忆，还要做到断网能写、强杀不丢、冲突绝不静默覆盖、公私/甲方数据硬隔离。**

**适合用 Subiculum 的场景：**
- 单机零守护开箱即用（CLI 或 `subiculum mcp-stdio`），需要时再加装 `subiculum[sync]` 启用跨设备（回环或 Tailnet `100.64.0.0/10`）离线主从同步。
- **断网 `Outbox-First` 排队 + 强杀恢复**：主节点停机时副本照常写队列并读己之写；即使强杀副本并删掉衍生 `local_overlay.json`，重启后仍能从 `outbox.jsonl` 重建并幂等追平。
- **多分支显式 `CAS` 冲突消解**：绝不调用 LLM 瞎合并并发编辑，`conflict_sets` / `conflict_members` 完整保留各分支，需携带 `expected_conflict_version` 显式裁决。
- **数据库层项目硬隔离与授权子集快照**：SQLite 复合外键、`CHECK` 与 `INSERT`/`UPDATE` 触发器拦死跨项目关系；副本拿到的子集快照会从授权数据重新建库建索引并校验磁盘内容。
- **零 LLM 调用成本的中文/双语混合检索**。

**不适合用 Subiculum 的场景：**
- 多名互不信任用户共用同一系统账户或 HTTP 端口的多租户 SaaS（详见 [`SECURITY.md`](SECURITY.md)）。
- 只追求单机最轻安装体积（零依赖纯 Python 或 Go/Rust 单二进制 SQLite MCP 同类工具更轻）。
- 需要自动调 LLM 从闲聊流里抽取事实（这类需求更适合 Mem0 / Zep / Letta）。

---

## 30 秒上手（源码安装，零守护进程）

无需 Docker、无需后台常驻服务、无需 `config.toml`、无需监听端口：

```bash
git clone https://github.com/Zhangxiancheng63/subiculum.git
cd subiculum

# 推荐：单机 CLI/MCP + 本地 BGE 语义向量检索
uv tool install ".[embed]"    # 或：pip install ".[embed]"

# 极简核心（不含 fastembed/onnxruntime，仅 --embedder fake 烟测）
uv tool install .

# 全量（语义检索 + 多机主从同步）
uv tool install ".[all]"

# 1. 零配置体检
subiculum doctor --json

# 2. 写入与检索
subiculum write --project default --title "SQLite WAL tuning" --body "Use synchronous=NORMAL with busy_timeout" --tags "sqlite,perf" --json
subiculum search --project default --query "WAL synchronous busy_timeout" --json

# 3. 无损在线 SQLite 备份（含全部项目、历史版本、冲突集合与关系）
subiculum backup --to ./subiculum-backup.db --json
```

*(PyPI 尚未发包，当前请使用源码安装。`--embedder fake` 仅用于零下载管线烟测，绝不要把 fake 结果当成召回质量。)*

**零端口 MCP 接入**：在客户端注册 `subiculum mcp-stdio`（通过 JSON-RPC 2.0 暴露 8 个工具并支持批量请求）。在 `role = "replica"` 副本配置下，本地写 CLI 与 `mcp-stdio` 会**直接拒绝执行**，确保写入绝不绕开 `outbox.jsonl`，请改连 `subiculum serve --role replica`。

---

## 公开召回基准与消融实证（零 LLM 调用）

以下全部检索评测均使用 **0 次 LLM API 调用**。我们严格区分**第三方公开 IR 基准**、**真实中文工程笔记消融**、**仓库合成回归套**与**竞品端到端 LLM QA 分数**，绝不拿不同口径的数据硬比。

### 1. 第三方公开基准：BEIR `SciFact` 与 `NFCorpus` 全量测试集

可由 [`bench/run_public_benchmark.py`](bench/run_public_benchmark.py) 复现（先从 `public.ukp.informatik.tu-darmstadt.de/thakur/BEIR/datasets/` 下载 `scifact.zip` 与 `nfcorpus.zip` 解压；模型 `BAAI/bge-small-en-v1.5`，`dim=384`，`int8 sqlite-vec`，`chunk_max_chars=1800`，`chunk_overlap=200`，原始 JSON 存档在 [`bench/results/`](bench/results/)）。融合权重沿用 Subiculum 默认值，未在 BEIR 测试集上调参。

#### BEIR `SciFact`（`5,183` 篇论文摘要，`300` 道测试题）

| 方法 | Hit@5 | Recall@5 | Recall@10 | **NDCG@10** | MRR@10 | CPU p50 (ms) |
|---|---:|---:|---:|---:|---:|---:|
| 零模型 `char_bigram` 基线 | 15.00% | 14.61% | 16.28% | 12.67% | 0.1174 | 48.3 |
| Subiculum `FTS5-only`（`fts_en` porter BM25） | 77.33% | 74.93% | 79.28% | 67.80% | 0.6468 | 62.7 |
| Subiculum `Vector-only`（`int8` sqlite-vec） | 78.67% | 76.94% | 84.86% | 71.80% | 0.6806 | **39.8** |
| Subiculum `Naive RRF (k=60)` | 79.33% | 77.68% | 85.01% | 71.79% | 0.6820 | 104.3 |
| **Subiculum `Hybrid`（`hybrid_search`）** | **81.00%** | **79.43%** | **86.79%** | **73.85%** | **0.7016** | 103.8 |

*官方公开 `SciFact` 参考（`nDCG@10`，二值相关性下线性与指数 DCG 等价）*：BEIR 论文 **BM25**（Anserini）`66.5%` · **`Contriever-msmarco`** `67.7%`（无监督 `Contriever` 为 `64.9%`） · **SPLADE**（`arXiv:2306.07471` Table 2）`69.9%` · HuggingFace **`bge-small-en-v1.5` float32 模型卡** `71.275%`（`Recall@10 = 83.62%`）。

#### BEIR `NFCorpus`（`3,633` 篇生物医学文档，`323` 道测试题，`trec_eval` 线性增益 `nDCG@10`）

| 方法 | Hit@5 | Recall@5 | Recall@10 | **NDCG@10** | MRR@10 | CPU p50 (ms) |
|---|---:|---:|---:|---:|---:|---:|
| 零模型 `char_bigram` 基线 | 14.86% | 1.49% | 2.21% | 4.64% | 0.1018 | 17.0 |
| Subiculum `FTS5-only`（`fts_en` porter BM25） | 65.02% | 12.20% | 15.34% | 32.73% | 0.5365 | **7.1** |
| Subiculum `Vector-only`（`int8` sqlite-vec） | 64.71% | 13.17% | 16.26% | 34.13% | 0.5287 | 25.8 |
| Subiculum `Naive RRF (k=60)` | **69.35%** | 14.08% | **17.63%** | 36.13% | **0.5622** | 35.5 |
| **Subiculum `Hybrid`（`hybrid_search`）** | 68.73% | **14.18%** | 17.30% | **36.20%** | 0.5591 | 39.0 |

*官方公开 `NFCorpus` 参考（`nDCG@10`，`trec_eval` 线性增益）*：BEIR 论文 **BM25** `32.5%` · **`Contriever-msmarco`** `32.8%`（无监督 `Contriever` 为 `31.7%`） · HuggingFace **`bge-small-en-v1.5` float32 模型卡** `34.305%`（`Recall@10 = 16.20%`） · **SPLADE**（`arXiv:2306.07471` Table 2）`34.5%`。*（两组数据集均为 `fts_profile="en_porter_unicode61+zh_dual"` 从头重建索引、`reused_db=false`。）*

**实测亮点与坦白局：**
1. **英文原生 `fts_en`（`porter unicode61` + 停用词过滤）又快又准**：纯英文正文查询自动走单次原生 SQLite `porter` BM25 查询，`SciFact` 上 `FTS5-only` 从 `54.08%`（`223.1 ms`）跃升至 **`67.80%`（`62.7 ms`，提速 `3.56×`）**，`NFCorpus` 上从 `28.96%`（`43.5 ms`）跃升至 **`32.73%`（`7.1 ms`，提速 `6.13×`）**，双双反超 BEIR 官方 BM25（`66.5%` / `32.5%`），同时保留 `fts_zh` 不影响中文与代码标识符召回。
2. **未在测试集调参下的 `Hybrid` 表现**：`SciFact` 上 `Subiculum Hybrid` 达到 **`73.85%` `nDCG@10` / `86.79%` `R@10`**（高于纯向量 `71.80%`、`Naive RRF 71.79%`、`bge-small` 模型卡 `71.275%`、SPLADE `69.9%`、`Contriever-msmarco 67.7%` 与 BM25 `66.5%`）；`NFCorpus` 上达到 **`36.20%` `nDCG@10`**（高于纯向量 `34.13%`、SPLADE `34.5%`、模型卡 `34.305%`、`Contriever-msmarco 32.8%` 与 BM25 `32.5%`，与 `Naive RRF 36.13%` 基本持平，而 `Naive RRF` 在 `Hit@5` / `R@10` / `MRR@10` 三项略高）。
3. **不藏细节**：当前尚未在同管线下跑 `float32` 对照，因此不宣称 `int8` 绝对无损；`NFCorpus` 上 `Naive RRF` 的 `Hit@5` / `R@10` / `MRR@10` 仍略微高出 Hybrid 零点几个百分点（`69.35%`/`17.63%`/`0.5622` vs `68.73%`/`17.30%`/`0.5591`）。

### 2. 真实中文双语工程笔记消融（脱敏参考，非公开语料）

在 **723 篇活跃笔记 / 10,286 个分块 / 8 个隔离项目** 上实测 **131 道真实正例题**（`DEV_28`: 25，`BLIND_50`: 46，`PARAPHRASE_60`: 60 口语改写；`BAAI/bge-small-zh-v1.5` 512 维 `int8`，隔离 **`138/138` 零泄漏**）：

| 方法 | 131 题 **Recall@1** | 131 题 **Recall@5** | `PARAPHRASE_60` R@1 / R@5 / MRR | `DEV_28` R@1 / R@5 | `BLIND_50` R@1 / R@5 |
|---|---:|---:|---:|---:|---:|
| 零模型 `char_bigram`（含摘要别名） | 49.62% (65/131) | 74.05% (97/131) | 31.67% / 66.67% / 0.4639 | 60.00% / 68.00% | 67.39% / 86.96% |
| `FTS5-only` | 61.07% (80/131) | 83.97% (110/131) | 55.00% / 85.00% / 0.6638 | 60.00% / 80.00% | 69.57% / 84.78% |
| `Vector-only`（`doc+chunk` max） | 68.70% (90/131) | 83.97% (110/131) | 76.67% / 91.67% / 0.8269 | 40.00% / 60.00% | 73.91% / 86.96% |
| `Naive RRF (k=60)` | 69.47% (91/131) | 86.26% (113/131) | 75.00% / 90.00% / 0.8121 | 48.00% / 80.00% | 73.91% / 84.78% |
| **Subiculum `Hybrid`（默认）** | **75.57% (99/131)** | **91.60% (120/131)** | 75.00% / **95.00%** / 0.8081 | **72.00%** / **84.00%** | **78.26%** / **91.30%** |
| Subiculum `Hybrid (deep_rerank=True)` | 72.52% (95/131) | **93.89% (123/131)** | 71.67% / **95.00%** / 0.8039 | 68.00% / **88.00%** | 76.09% / **95.65%** |

*零字面重合的口语题（`PARAPHRASE_60`，在未改动的 `fts_zh` 路径上测得）上，零模型 `char_bigram` 首位跌至 `31.67%`，纯向量在 `PARAPHRASE_60` 的 `R@1` / `MRR` 上略高于 Hybrid（`76.67% / 0.8269` vs `75.00% / 0.8081`）；而 131 题汇总的 `R@1` 与 `R@5` 由 `Hybrid` 领跑（领先 `FTS5-only` 达 **`+14.5 pp` R@1**，领先朴素 RRF **`+6.1 pp` R@1**）。*

*(注：[`bench/corpus/`](bench/corpus/) 下 300 篇合成中文笔记仅保留作 CI 回归烟测；因题面与 `aliases` 同源，纯字面算法也能打平 Recall@5，因此**不**将其作为语义召回实力证明。)*

### 3. 竞品公开数据横向参考（严格区分口径）

切记：**0 次 LLM 的检索召回率（`Recall@K` / `nDCG@10`）不能与带读题/裁判大模型的端到端问答准确率（`LoCoMo` / `LongMemEval-S` QA / `BEAM`）直接比数字大小。**

| 口径分类 | 系统 | 数据集 / 模式 | 公开成绩 | 成本 / 上下文 | 来源 |
|---|---|---|---|---|---|
| **纯检索（0 LLM）** | **Subiculum v0.1.0** | BEIR `SciFact` / `NFCorpus` | `nDCG@10`：**73.85%** / **36.20%**（`FTS5-only`: `67.80%` / `32.73%`） | 0 LLM（`int8` SQLite + `fts_en` porter BM25） | 本仓 `bench/results/` |
| **纯检索（0 LLM）** | `doobidoo/mcp-memory-service` | `LongMemEval-S`（session，500 题） | `R@5`: `86.0%` · `R@10`: `93.0%` · `nDCG@10`: `82.9%` | 0 LLM（`all-MiniLM-L6-v2`） | [GitHub BENCHMARKS.md](https://github.com/doobidoo/mcp-memory-service/blob/main/docs/BENCHMARKS.md) |
| **纯检索（0 LLM）** | `xerj v1.0.0-rc.100`（转引自 `mcp-memory-service`） | `xerj` 75 题基准 | `Hit@5`: `94.7%` 语义 / `93.3%` 混合（`Update`: `13.3%`） | 0 LLM（`all-MiniLM-L6-v2`） | [GitHub BENCHMARKS.md](https://github.com/doobidoo/mcp-memory-service/blob/main/docs/BENCHMARKS.md) |
| **LLM 问答（厂商自报）** | Mem0 Platform | `LongMemEval-S` / `LoCoMo` / `BEAM 1M` | `94.4%` / `92.5%` / `64.1%` | ~6.8k–7.0k token + LLM | [Mem0 Docs](http://docs.mem0.ai/core-concepts/memory-evaluation) |
| **LLM 问答（厂商自报）** | Zep | `LongMemEval-S` / `LoCoMo` | `90.2%` / `94.7%` | 4.4k–5.8k token + GPT-5.4 | [Zep Benchmarks](https://www.getzep.com/research/memory-benchmarks) |
| **LLM 问答（厂商自报）** | `mnemosyne-oss/mnemosyne` v3.0.0 | `BEAM 100K` | `65.2%` | 本地 SQLite + LLM 读题 | [GitHub README](https://github.com/mnemosyne-oss/mnemosyne) |
| **LLM 问答（厂商自报）** | Hindsight / Honcho / Supermemory | `LongMemEval-S` | `94.6%` / `90.4%` / `85.2%`（5 月）· `94.0%`（11 月） | 分属不同实验与模型 | [Leaderboard](https://aiagentmemory.org/articles/agent-memory-leaderboard/) · [SM May](https://supermemory.ai/research/longmembench/) · [SM Nov](https://supermemory.ai/research/runs/longmemeval/) |
| **LLM 问答（MemTensor 统一框架）** | Mem0 / Zep-Graphiti / Letta / MemOS* / Hindsight / Supermemory | `OmniMemEval` `LongMemEval-S` | `56.0%` / `79.8%` / `77.7%` / `89.2%` / `72.2%` / `66.1%` | 统一框架（856–117k token） | [OmniMemEval](https://github.com/MemTensor/OmniMemEval/blob/main/docs/user_memory/benchmark_results/longmemeval.md) |

*（\*注：`OmniMemEval` 与 `MemOS` 均由 `MemTensor` 组织发布，`MemOS` 行存在评测方关联，请勿整表视为完全第三方独立复测。）*

*(说明：脚本已支持 `--dataset longmemeval-s`，方便有 GPU 或离线算力的用户直接复现 500 题 `LongMemEval-S` 纯检索；本版未跑完 1.9 万会话全量，因此暂不填写 `Subiculum` 的 `LongMemEval-S` 分数。)*

---

## 入口权限与已知限制

- **副本写保护**：`role = "replica"` 配置或副本库直接拒绝本地 `write`/`resolve`/`import`/`project add`/`bump-epoch` 与 `mcp-stdio`，必须经副本 HTTP 服务走 `Outbox-First` 队列。
- **备份 vs 导出**：`subiculum export` 仅为单项目平面内容迁移（`lossless: false`，不含其他项目、修订历史、冲突集合与关系）；灾备与卸载前请务必使用 `subiculum backup --to <file.db>`（副本还需同步备份 `outbox.jsonl` 与 `local_overlay.json`）。
- **按需安装可选依赖**：默认 `pip install .` 仅含 `PyYAML`、`jieba`、`numpy`、`sqlite-vec`；语义向量混合检索按需装 `.[embed]`（`fastembed`），多机主从同步按需装 `.[sync]`（`httpx`/`psutil`），一键全装用 `.[all]`。
- **默认中文优先**：默认模型 `BAAI/bge-small-zh-v1.5`、`jieba` 与 `chunk_atom_text(max_chars=350)` 面向中文工程笔记调优；英文语料请显式传入 `BAAI/bge-small-en-v1.5` 与 `max_chars=1800`。
- **提示词注入边界**：`SessionStart` Hook 的 `<subiculum-untrusted-memory>` 仅作边界标识与伪造闭合标签转义，不能单独替代消费端对敏感操作的确认门禁。

## 开发与校验

```bash
pip install -e ".[dev,sync]"
ruff check subiculum tests bench scripts
pytest tests/ -v
python bench/run_benchmark.py --quick --embedder fake
python scripts/security_gate.py --check-history
```

## License

Apache License 2.0. See [LICENSE](LICENSE).
