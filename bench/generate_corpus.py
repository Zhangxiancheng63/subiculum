#!/usr/bin/env python3
"""Deterministic generator for Subiculum's 300-note synthetic bilingual benchmark corpus and query set.

Generates:
  - bench/corpus/alpha-core/*.md  (120 synthetic notes)
  - bench/corpus/beta-api/*.md    (100 synthetic notes)
  - bench/corpus/gamma-ops/*.md   (80 synthetic notes)
  - bench/queries.json            (60 labeled retrieval queries + 20 cross-project authz probes)

All content is 100% synthetic, fictionalized, and free of real names, companies, clients,
phone numbers, ID numbers, local absolute paths, or non-example private IPs.
"""

from __future__ import annotations

import json
import random
import re
import shutil
import sys
from pathlib import Path
from typing import Any

import yaml

BENCH_DIR = Path(__file__).resolve().parent
CORPUS_DIR = BENCH_DIR / "corpus"
QUERIES_PATH = BENCH_DIR / "queries.json"
SEED = 20261223

PROJECT_COUNTS = {
    "alpha-core": 120,
    "beta-api": 100,
    "gamma-ops": 80,
}

# ---------------------------------------------------------------------------
# Hand-authored 60 target notes (24 alpha-core, 21 beta-api, 15 gamma-ops)
# Queries deliberately avoid copying note titles verbatim and avoid leaking
# colloquial query phrases into frontmatter aliases/summary.
# ---------------------------------------------------------------------------

TARGETS: list[dict[str, Any]] = [
    # ==================== ALPHA-CORE: exact_ident (8) ====================
    {
        "project": "alpha-core",
        "slug": "tx-lock-wait-timeout",
        "title": "订单库行级互斥等待超时排障手册",
        "note_type": "troubleshooting",
        "tags": ["postgresql", "locking", "transaction"],
        "aliases": ["row lock timeout", "pg_locks 排障"],
        "summary": "定位并处置高并发事务争用同一账户行引发的等待超限异常。",
        "query_category": "exact_ident",
        "query": "ERR_TX_LOCK_WAIT_4091 事务等待行锁超时怎么排查",
        "authz_anchor": "ANCHOR_ALPHA_TX4091_Z7Q",
        "body": """## 现象与日志特征

当 `svc-ledger` 在峰值窗口并发更新同一余额汇总行时，应用层会返回错误码 `ERR_TX_LOCK_WAIT_4091`（对应底层 SQLSTATE `55P03`），并伴随 p99 写入耗时骤升。

## 排查步骤

1. 在只读排障会话执行 `SELECT pid, wait_event_type, wait_event, query FROM pg_stat_activity WHERE wait_event = 'Lock';` 识别阻塞链头部会话。
2. 结合 `pg_locks` 关联 `granted = false` 与 `granted = true` 的记录，确认持锁事务是否夹杂远程 RPC 调用。
3. 核查连接参数 `lock_timeout = '1500ms'` 与 `statement_timeout = '5000ms'`，防止请求无上限堆积占满连接池。

## 处置与验证

将外部通知与风控校验移出数据库事务边界，按主键字典序批量加锁，并在应用层对 `ERR_TX_LOCK_WAIT_4091` 启用带抖动（jitter）的有限重试。压测基线标记 `ANCHOR_ALPHA_TX4091_Z7Q`。""",
    },
    {
        "project": "alpha-core",
        "slug": "pg-prepared-xacts",
        "title": "两阶段提交预备事务容量配置指南",
        "note_type": "reference",
        "tags": ["postgresql", "2pc", "distributed-tx"],
        "aliases": ["prepared transactions", "XA 事务容量"],
        "summary": "说明数据库服务端允许并发挂起预备事务的参数基线与残留清理流程。",
        "query_category": "exact_ident",
        "query": "max_prepared_transactions=0 导致两阶段提交失败怎么调整",
        "authz_anchor": "ANCHOR_ALPHA_2PCMAX_M3R",
        "body": """## 典型报错

协调者 `svc-coordinator` 向 PostgreSQL 发送 `PREPARE TRANSACTION` 时抛出 `prepared transactions are disabled`，检查 `SHOW max_prepared_transactions;` 显示为 `0`。

## 配置基线

- 在 `postgresql.conf` 中设置 `max_prepared_transactions = 64`（不得高于 `max_connections` 的一半），修改后需要重启实例生效。
- 预备事务会阻止 VACUUM 清理早期行版本，必须配套监控视图 `pg_prepared_xacts` 中 `now() - prepared > interval '5 minutes'` 的孤儿记录。

## 孤儿恢复流程

先在协调者审计表中确认该 `gid` 最终决议为提交或回滚，再执行 `ROLLBACK PREPARED '<gid>';` 或 `COMMIT PREPARED '<gid>';`。演练编号 `ANCHOR_ALPHA_2PCMAX_M3R`。""",
    },
    {
        "project": "alpha-core",
        "slug": "grpc-keepalive-ping",
        "title": "RPC 长连接保活与服务端限频协同规范",
        "note_type": "troubleshooting",
        "tags": ["grpc", "networking", "keepalive"],
        "aliases": ["HTTP2 GOAWAY", "too_many_pings"],
        "summary": "避免客户端高频发送空载保活帧触发服务端主动断开连接。",
        "query_category": "exact_ident",
        "query": "grpc.keepalive_permit_without_calls 误触发 GOAWAY too_many_pings",
        "authz_anchor": "ANCHOR_ALPHA_GRPCKA_K8V",
        "body": """## 故障现象

`svc-order` 在夜间低峰期间反复出现 `ENHANCE_YOUR_CALM` 与 `GOAWAY (too_many_pings)`，紧接着触发重连风暴。

## 根因分析

客户端错误打开了 `grpc.keepalive_permit_without_calls = 1` 且将 `grpc.keepalive_time_ms` 设为 `10000`，而服务端 `grpc.http2.min_time_between_pings_ms` 维持默认值 `300000`（5 分钟），导致空闲连接持续踩线。

## 参数对齐方案

```yaml
client:
  grpc.keepalive_time_ms: 120000
  grpc.keepalive_timeout_ms: 20000
  grpc.keepalive_permit_without_calls: 0
server:
  grpc.http2.min_ping_interval_without_data_ms: 60000
  grpc.http2.max_ping_strikes: 2
```

调整后双端保持长连接稳定，夜间误断流归零。追踪标号 `ANCHOR_ALPHA_GRPCKA_K8V`。""",
    },
    {
        "project": "alpha-core",
        "slug": "sqlite-wal-autocheckpoint",
        "title": "嵌入式数据库日志检查点阈值调优",
        "note_type": "guide",
        "tags": ["sqlite", "wal", "storage"],
        "aliases": ["SQLite checkpoint", "WAL 膨胀控制"],
        "summary": "控制预写日志自动回写页数与长读事务阻塞引发的磁盘增长。",
        "query_category": "exact_ident",
        "query": "SQLite wal_autocheckpoint 设太大引发 -wal 文件膨胀",
        "authz_anchor": "ANCHOR_ALPHA_SQLWAL_P4N",
        "body": """## 问题背景

`svc-edge-cache` 将 `PRAGMA wal_autocheckpoint=2000;` 改为 `50000` 以追求写入吞吐，叠加只读快照连接未及时关闭，导致 `-wal` 侧车文件在数小时内涨至数 GB。

## 检查点机制要点

- `wal_autocheckpoint=2000`（默认 4KB 页下约 8MB）能在写吞吐与恢复时长之间取得平衡。
- 若存在长时间未提交的读快照，即使触发 `PASSIVE` 检查点也无法复用尾部帧，需要定期执行 `PRAGMA wal_checkpoint(TRUNCATE);` 并限制单次读事务存活时间。

## 观测指标

采集 `-wal` 文件字节数与 `busy/log/checkpointed` 三元组，连续三次 `busy=1` 时发出磁盘告警。样本键 `ANCHOR_ALPHA_SQLWAL_P4N`。""",
    },
    {
        "project": "alpha-core",
        "slug": "pg-idle-in-tx-timeout",
        "title": "空闲事务会话超时断连处置指南",
        "note_type": "troubleshooting",
        "tags": ["postgresql", "connection-pool", "timeout"],
        "aliases": ["idle in transaction", "SQLSTATE 25P03"],
        "summary": "治理应用拿到连接开启事务后长时间未提交引发的快照滞留与断开。",
        "query_category": "exact_ident",
        "query": "idle_in_transaction_session_timeout 触发 25P03 连接中断",
        "authz_anchor": "ANCHOR_ALPHA_IDLETX_W2D",
        "body": """## 告警特征

`svc-billing` 日志批量出现 `FATAL: terminating connection due to idle-in-transaction timeout`，客户端报错 `25P03`，伴随数据库 `pg_stat_activity` 中出现大量 `state = 'idle in transaction'`。

## 配置与代码边界

- 生产默认将 `idle_in_transaction_session_timeout` 设为 `15s`（批处理专用账号放宽到 `60s`）。
- 连接池必须开启 `test_on_borrow` 或健康探活，防止把服务端已终止的半开连接继续分发给业务协程。

## 根治手段

排查 ORM 隐式开启的读事务与异步生成器提前 `return` 路径，统一通过上下文管理器保证 `commit` 或 `rollback`。关联标记 `ANCHOR_ALPHA_IDLETX_W2D`。""",
    },
    {
        "project": "alpha-core",
        "slug": "pg-autovacuum-freeze",
        "title": "事务 ID 回卷阈值预防与应急清理",
        "note_type": "runbook",
        "tags": ["postgresql", "autovacuum", "maintenance"],
        "aliases": ["txid wraparound", "vacuum freeze"],
        "summary": "监测表级 age(relfrozenxid) 逼近上限时的防回卷冻结流程。",
        "query_category": "exact_ident",
        "query": "autovacuum_freeze_max_age 接近阈值出现 wraparound 告警",
        "authz_anchor": "ANCHOR_ALPHA_FREEZE_T9B",
        "body": """## 风险等级

当数据库全局最大 `age(datfrozenxid)` 逼近 `autovacuum_freeze_max_age`（默认 2 亿，调优建议 4 亿）且持续攀升时，实例会强制触发防回卷清理，甚至在余量不足 300 万时拒绝新写入。

## 诊断 SQL

```sql
SELECT relname, age(relfrozenxid) AS tx_age, pg_size_pretty(pg_total_relation_size(oid))
FROM pg_class
WHERE relkind = 'r'
ORDER BY tx_age DESC
LIMIT 15;
```

## 应急策略

优先确认是否有失效复制槽（`pg_replication_slots`）或长事务卡住 xmin horizon；解除阻塞后临时上调 `autovacuum_vacuum_cost_limit = 2000` 并针对热点大表分批运行 `VACUUM (FREEZE, VERBOSE) target_table;`。锚点 `ANCHOR_ALPHA_FREEZE_T9B`。""",
    },
    {
        "project": "alpha-core",
        "slug": "ledger-cas-err-code",
        "title": "账本修订号乐观并发校验规范",
        "note_type": "design",
        "tags": ["concurrency", "cas", "ledger"],
        "aliases": ["optimistic locking", "compare-and-swap"],
        "summary": "定义多节点并发更新同一账本记录时的修订号比对与冲突返回契约。",
        "query_category": "exact_ident",
        "query": "ERR_LEDGER_REV_CONFLICT_4120 乐观锁版本碰撞退避重试",
        "authz_anchor": "ANCHOR_ALPHA_CAS4120_H6F",
        "body": """## 写入协议

所有针对 `ledger_entries` 的状态跃迁必须携带客户端读取到的 `expected_rev`，SQL 采用原子条件更新：

```sql
UPDATE ledger_entries
SET balance_minor = ?, status = ?, entry_rev = entry_rev + 1
WHERE entry_id = ? AND entry_rev = ?;
```

若 `rowcount == 0`，服务端拒绝静默覆盖并明确返回 `ERR_LEDGER_REV_CONFLICT_4120` 以及当前最新版本号。

## 客户端退避

调用方收到 `ERR_LEDGER_REV_CONFLICT_4120` 后重新拉取权威快照、重算业务不变量，并采用 `base=25ms, cap=400ms` 的 Full Jitter 退避重试，最多 4 次。标号 `ANCHOR_ALPHA_CAS4120_H6F`。""",
    },
    {
        "project": "alpha-core",
        "slug": "raft-fencing-token",
        "title": "分布式租约防脑裂围栏令牌机制",
        "note_type": "adr",
        "tags": ["distributed-systems", "lease", "consistency"],
        "aliases": ["fencing token", "epoch guard"],
        "summary": "通过单调递增纪元号拦截 GC 停顿后苏醒的旧主节点迟到写入。",
        "query_category": "exact_ident",
        "query": "lease_fencing_epoch_min 拦截过期主节点幽灵写入",
        "authz_anchor": "ANCHOR_ALPHA_FENCE_R5C",
        "body": """## 背景与决策

仅靠分布式租约 TTL 无法阻止旧主节点在长时间 GC 停顿后继续向存储层发写请求。我们在存储网关引入强制校验参数 `lease_fencing_epoch_min`。

## 执行约束

1. 每次选举成功由协调服务颁发严格递增的 `fencing_epoch`。
2. 存储分片持久化已接收的最大纪元号，若来包纪元低于 `lease_fencing_epoch_min` 或小于分片当前水位，立即以 `409 STALE_LEADER_EPOCH` 丢弃。
3. 严禁依赖本地系统时钟比较先后顺序，单调性由仲裁组状态机保障。

## 验收结果

在故障注入暂停旧主 18 秒的演练中，迟到写入被 100% 拒绝。标识 `ANCHOR_ALPHA_FENCE_R5C`。""",
    },
    # ==================== ALPHA-CORE: colloquial_zh (8) ====================
    {
        "project": "alpha-core",
        "slug": "deadlock-ab-order",
        "title": "PostgreSQL 行锁环路死锁治理规范",
        "note_type": "troubleshooting",
        "tags": ["postgresql", "deadlock", "ordering"],
        "aliases": ["死锁环路", "AB-BA locking"],
        "summary": "规范多行资金划转场景下的统一加锁顺序，消除循环等待检测回滚。",
        "query_category": "colloquial_zh",
        "query": "高峰期下单接口老是卡顿报错，查下来是两笔操作互相占着对方要改的记录不肯放，怎么从根上避免",
        "body": """## 常见诱因

批量调账或双账户划转请求 A 先锁定行 `acct_101` 再请求 `acct_202`，并发请求 B 却按相反顺序执行，数据库检测器在 `deadlock_timeout`（默认 1 秒）后中止其中一方并抛出 `40P01`。

## 工程约束

- 在进入事务前对所有目标主键执行 `sorted(set(account_ids))` 升序排列，使用 `SELECT ... FOR UPDATE ORDER BY account_id` 一次性获取全部互斥锁。
- 对跨表聚合更新固定父表优先、子表其次的全局拓扑顺序。
- 避免将无关索引列包含在热路径 `UPDATE` 中，减少额外索引行争用。

## 复核方式

开启 `log_lock_waits = on`，在压测环境下确认 `pg_stat_database.deadlocks` 增量保持为 0。""",
    },
    {
        "project": "alpha-core",
        "slug": "tcc-empty-rollback",
        "title": "TCC 分布式事务防空回滚与悬挂状态机",
        "note_type": "design",
        "tags": ["distributed-tx", "tcc", "idempotency"],
        "aliases": ["TCC 悬挂", "空回滚保护"],
        "summary": "利用事务控制表记录 Try/Confirm/Cancel 三态流转，杜绝异常乱序引发资源永久冻结。",
        "query_category": "colloquial_zh",
        "query": "库存预扣那一步网络丢包没到，后面补偿请求先跑过来了，接着延迟的扣减又到了，余额一直挂着不释放",
        "body": """## 状态乱序模型

在 Try-Confirm-Cancel 协议中，若 Try 分支因网络抖动滞后于 Cancel 到达参与者，参与者会先遭遇“空回滚”（找不到预留记录），随后迟到的 Try 再次冻结资源且永无后续撤销信号，形成资源悬挂。

## 控制表设计

维护独立 `tx_branch_log(xid, branch_id, phase)` 唯一主键表：

- `Cancel` 到达时若发现无记录，先插入 `phase='CANCELED'` 占位墓碑再返回成功（防空回滚）。
- `Try` 执行时若插入冲突或已见 `CANCELED` 标记，立即拒绝冻结并返回失败（防悬挂）。
- `Confirm` 与 `Cancel` 自身均需幂等可重入。

## 巡检兜底

后台对账任务扫描超过 10 分钟仍停留在 `TRYING` 的记录，按协调者全局状态推进终态收口。""",
    },
    {
        "project": "alpha-core",
        "slug": "outbox-cdc-relay",
        "title": "Transactional Outbox 本地消息表与幂等投递",
        "note_type": "adr",
        "tags": ["outbox", "messaging", "reliability"],
        "aliases": ["本地消息表", "可靠事件投递"],
        "summary": "通过业务表与发件箱表同库原子提交解耦数据库写入与消息队列发布。",
        "query_category": "colloquial_zh",
        "query": "改完账本库再发队列消息，中间进程挂了导致下游一直没收到通知，既不想丢消息也不想重复扣款该怎么设计",
        "body": """## 决策背景

业务代码先提交关系库再直接调用 MQ 客户端存在双写故障窗：进程崩溃会导致业务成功而事件丢失，反向先发 MQ 则可能因回滚发出幽灵事件。

## 核心方案

1. 业务表变更与 `outbox_events(event_id, topic, payload_json, published_at)` 插入放在同一个本地 ACID 事务内提交。
2. 独立中继进程（Relay）轮询或经 CDC 捕获未发布事件，至少一次（at-least-once）投递至消息代理后标记状态。
3. 下游消费者维护 `consumed_event_ids` 唯一索引表，在同一事务内判重并执行业务变更，达成端到端等效精确一次（effectively-once）。

## 清理策略

已投递且超过 7 天的事件按分区归档或 `DROP PARTITION`，防止发件箱表持续膨胀拖慢轮询索引。""",
    },
    {
        "project": "alpha-core",
        "slug": "pg-pool-exhaustion",
        "title": "连接池长事务占用与泄漏回收策略",
        "note_type": "troubleshooting",
        "tags": ["connection-pool", "postgresql", "diagnostics"],
        "aliases": ["连接池打满", "connection leak"],
        "summary": "排查应用层未归还连接或慢外部调用挂起连接导致的池耗尽假死。",
        "query_category": "colloquial_zh",
        "query": "核心服务隔半天就集体报拿不到数据库连接，但是看机器 CPU 和内存都挺空闲，重启一下马上又好了",
        "body": """## 症状判断

主机计算资源充裕而业务线程全阻塞在 `pool.acquire()` 超时，通常说明活跃连接被异常分支遗忘未关闭，或少数慢查询长期霸占槽位无法归还。

## 定位手法

- 在连接池启用借出堆栈采样与 `max_lifetime = 1800s`、`leak_detection_threshold = 10s`。
- 检查异步任务被取消（CancelledError）或异常分支是否绕过了 `finally: conn.close()`。
- 通过 `pg_stat_activity` 按 `state` 与 `backend_xid` 分布区分真实慢 SQL 与纯应用侧泄漏。

## 预防措施

严禁跨 `await http_client.post(...)` 持有数据库连接，并按读写分离配置独立池上限，避免报表查询饿死核心交易路径。""",
    },
    {
        "project": "alpha-core",
        "slug": "sqlite-busy-writer",
        "title": "SQLite WAL 单写者排队与短事务约束",
        "note_type": "guide",
        "tags": ["sqlite", "concurrency", "wal"],
        "aliases": ["SQLITE_BUSY", "单写者队列"],
        "summary": "降低多协程竞争 SQLite 写锁时立即返回忙碌错误的概率。",
        "query_category": "colloquial_zh",
        "query": "边写库边调外部接口以后，其它写入请求老是瞬间失败提示库被占住了，有什么轻量办法改顺",
        "body": """## 机制原因

SQLite 即使启用 `journal_mode=WAL` 实现读写并发，同一时刻仍只允许一个写事务推进提交。如果写事务期间穿插网络等待或未设等待宽限，并发写入者会立刻撞上 `SQLITE_BUSY`。

## 优化三板斧

1. 全部连接初始化时设置 `PRAGMA busy_timeout = 5000;` 并开启 `BEGIN IMMEDIATE` 避免读锁升级死锁。
2. 将所有外部 RPC、模型推理和文件压缩移至事务外，事务内只保留毫秒级纯 SQL 读写。
3. 多线程/多协程写入场景收敛到单一异步写队列 Actor 串行化提交，可顺带合并微小写入批次降低 `fsync` 频率。""",
    },
    {
        "project": "alpha-core",
        "slug": "pg-hot-update-fillfactor",
        "title": "PostgreSQL HOT 更新链与表填充因子调优",
        "note_type": "guide",
        "tags": ["postgresql", "storage", "tuning"],
        "aliases": ["fillfactor", "table bloat"],
        "summary": "通过预留数据页空闲比例激活同页堆元组更新，抑制频繁变更表的索引膨胀。",
        "query_category": "colloquial_zh",
        "query": "某张状态表几乎没有新增行，只是反复改同一列数字，结果磁盘体积翻了几倍，索引也越来越胖",
        "body": """## 底层原因

PostgreSQL 采用 MVCC 多版本存储，每次 `UPDATE` 都会写入新行版本。当数据页默认 `fillfactor=100` 毫无余量时，新版本被迫跨页存放，无法触发 Heap-Only Tuple（HOT）优化，进而连带往所有二级索引追加冗余项。

## 调优动作

- 将高频更新且不修改索引列的计数器/状态表调整为 `ALTER TABLE job_state SET (fillfactor = 70);`。
- 配套更积极的 `autovacuum_vacuum_scale_factor = 0.02`，及时回收同页死元组供后续更新复用。
- 对已膨胀表低峰期采用在线重整工具重建物理页，并观测 `pg_stat_user_tables.n_tup_hot_upd / n_tup_upd` 命中率是否升至 80% 以上。""",
    },
    {
        "project": "alpha-core",
        "slug": "grpc-retry-storm",
        "title": "微服务链路级重试放大与预算熔断",
        "note_type": "postmortem",
        "tags": ["microservices", "retry", "resilience"],
        "aliases": ["retry amplification", "雪崩复盘"],
        "summary": "消除多层调用栈叠乘重试次数导致的故障放大与恢复期拥塞。",
        "query_category": "colloquial_zh",
        "query": "下游稍微抖了一秒钟，结果调用方一层层拼命重发请求，本来小抖动直接把整条链路打趴下了",
        "body": """## 事故经过

网关、订单服务、账务服务各自配置了 3 次同步重试。底层存储发生 1.2 秒抖动后，单次外部请求被放大为 `3 × 3 × 3 = 27` 倍流量洪峰，将本应快速恢复的节点彻底压垮。

## 治理规范

- **只在最靠近失败源的一层重试**，向上层透传明确的可重试/不可重试标志（如 `non_retryable`）。
- 为客户端配置令牌桶重试预算（Retry Budget）：重试流量不得超过正常请求数的 10%。
- 使用指数退避加随机抖动，并禁止对超时已接近上游 Deadline 剩余时间的请求继续重发。""",
    },
    {
        "project": "alpha-core",
        "slug": "cqrs-read-lag",
        "title": "CQRS 读写分离异步投影延迟处理",
        "note_type": "design",
        "tags": ["cqrs", "consistency", "eventual"],
        "aliases": ["read-your-writes", "投影滞后"],
        "summary": "保障用户在写入成功后立即查询列表时能观察到自身最新状态。",
        "query_category": "colloquial_zh",
        "query": "用户刚提交完表单刷新列表页却看不到自己刚写的东西，等两秒再刷又有了，交互上怎么稳住体验",
        "body": """## 矛盾点

命令端写主库后异步更新读模型投影，存在数百毫秒至数秒的复制延迟；如果界面立即回查读副本，容易造成用户误判“提交没成功”而重复点击。

## 组合解法

1. 写接口响应携带最新写入水位（`min_projection_rev` 或 WAL LSN）与主键 ID。
2. 客户端短窗口（如 3 秒内）携带该水位查询；读服务若发现投影水位落后，则定向回源主库读取或短时间走会话粘滞路由。
3. 列表端配合乐观更新（Optimistic UI）展示“处理中”占位态，避免硬阻塞页面交互。""",
    },
    # ==================== ALPHA-CORE: bilingual_concept (8) ====================
    {
        "project": "alpha-core",
        "slug": "idempotency-key-adr",
        "title": "ADR-014 账务写接口幂等键存储设计",
        "note_type": "adr",
        "tags": ["idempotency", "api-design", "ledger"],
        "aliases": ["Idempotency-Key", "防重放"],
        "summary": "使用请求指纹与唯一键表在至少一次网络语义下确保资金变更精确生效一次。",
        "query_category": "bilingual_concept",
        "query": "at-least-once 重试下如何用 idempotency key 保证扣款只生效一次",
        "body": """## 决策摘要

所有涉及扣款与划转的 `POST` 写操作强制要求客户端传入全局唯一 `Idempotency-Key`（UUIDv7），服务端在同一数据库事务内写入 `idempotency_records(key, body_sha256, state, response_json)`。

## 关键边界

- 相同 key 且相同请求体哈希：直接重放已缓存的终态响应，跳过二次扣款。
- 相同 key 但请求体哈希不同：拒绝并返回 `422 PAYLOAD_MISMATCH`，防止键复用误伤。
- 处理中并发到达：返回 `409 IN_FLIGHT`，引导调用方短暂退避后轮询结果。

## TTL 与归档

幂等记录在线保留 72 小时覆盖全部重试窗口，过期记录按日分区卸载至冷存储审计库。""",
    },
    {
        "project": "alpha-core",
        "slug": "split-brain-quorum",
        "title": "ADR-019 多机房脑裂防护与多数派仲裁",
        "note_type": "adr",
        "tags": ["raft", "quorum", "multi-region"],
        "aliases": ["majority quorum", "分区容错"],
        "summary": "采用奇数投票节点与跨区仲裁机制消除网络隔断引发的双主并发写入。",
        "query_category": "bilingual_concept",
        "query": "multi-region 网络分区时怎么避免 split brain 和双主数据分叉",
        "body": """## 架构原则

双中心对称部署在专线中断时无法靠自身投票区分“对端宕机”与“链路中断”。本系统采用三可用区（AZ-A / AZ-B / AZ-C，其中 C 为轻量 Witness 仲裁节点）构成 majority quorum（N=3，Q=2）。

## 行为约束

- 任一孤立分区若持有票数 `< floor(N/2) + 1`，必须主动降级为只读模式并拒收任何主写请求。
- 禁止配置激进的自动摘除强制升主脚本；确需灾难切换时由人工在控制面显式 `bump epoch` 并归档旧分支日志。
- 复制通道携带单调 `(epoch, seq)` 水位，恢复后拒绝低 epoch 节点反向覆盖新主。""",
    },
    {
        "project": "alpha-core",
        "slug": "plan-cache-generic",
        "title": "PostgreSQL 预编译语句执行计划倾斜复盘",
        "note_type": "postmortem",
        "tags": ["postgresql", "query-planner", "performance"],
        "aliases": ["plan_cache_mode", "generic plan"],
        "summary": "解释参数化查询连续执行五次后切换通用计划引发的索引失效现象。",
        "query_category": "bilingual_concept",
        "query": "prepared statement 切到 generic plan 后突然全表扫描变慢怎么定位",
        "body": """## 现象复盘

`svc-dispatch` 在大租户与小租户混布的表上使用预编译语句，前五次按具体租户 ID 走 custom plan（索引扫描 2ms），第六次起 PostgreSQL 切换到忽略具体值的 generic plan，低估数据倾斜后选择顺序扫描，单次查询飙升至 850ms。

## 诊断与修复

1. 开启 `auto_explain.log_min_duration = '200ms'` 并对比第六次执行前后的执行计划差异。
2. 对倾斜度高的租户检索 SQL，在会话或查询级设置 `plan_cache_mode = force_custom_plan`。
3. 长期治理上为超高频大租户补充局部索引或拆分热点分片，确保统计信息 `default_statistics_target = 200`。""",
    },
    {
        "project": "alpha-core",
        "slug": "gc-pause-tail-latency",
        "title": "高并发聚合服务 P99 尾延迟毛刺分析",
        "note_type": "troubleshooting",
        "tags": ["performance", "gc", "latency"],
        "aliases": ["STW pause", "tail latency"],
        "summary": "定位大对象分配与老年代回收触发的周期性毛刺并收紧分代内存配额。",
        "query_category": "bilingual_concept",
        "query": "JVM 或运行时 stop-the-world GC 导致 p99 tail latency 周期性飙高",
        "body": """## 特征识别

平均响应时间维持 18ms，但每隔 40 秒左右出现持续 220ms–400ms 的 p99 毛刺尖峰，所有请求同时延迟上升且与外部依赖无关。

## 排查证据

打开安全点日志与 GC pause 直方图后，发现大 JSON 聚合响应直接晋升老年代，触发并发标记失败退化为全停顿压缩回收。

## 优化路径

- 流式输出大响应体并复用字节缓冲池，减少短命巨型对象分配。
- 将堆内存上限与容器 cgroup limit 保持 25% 缓冲余量，切换低停顿收集器并将目标停顿时间设为 `50ms`。
- 调整后 p99 从 380ms 回落至 46ms，且毛刺频率大幅下降。""",
    },
    {
        "project": "alpha-core",
        "slug": "schema-expand-contract",
        "title": "ADR-022 在线字段重构兼容演进方案",
        "note_type": "adr",
        "tags": ["database", "migration", "zero-downtime"],
        "aliases": ["parallel change", "在线改表"],
        "summary": "通过四阶段双写迁移实现零停机字段重命名与类型变更。",
        "query_category": "bilingual_concept",
        "query": "零停机发布时用 expand and contract 模式安全改表结构",
        "body": """## 为何禁止直接改列

滚动发布期间新旧版本应用实例同时在线，直接执行 `ALTER TABLE ... RENAME COLUMN` 会导致未升级的老实例立刻报错。

## 四阶段演进

1. **Expand**：新增可空目标列（及并发构建索引 `CREATE INDEX CONCURRENTLY`），对线上读写零阻塞。
2. **Dual-Write**：新版本应用双写新旧两列，读路径优先读旧列或按灰度开关比对差异。
3. **Backfill**：以限速小批次脚本补齐历史行并验证行数与抽样哈希一致，切换读路径到新列。
4. **Contract**：观察完整一个发布周期且确认零老代码读取后，再删除旧列与双写逻辑。""",
    },
    {
        "project": "alpha-core",
        "slug": "rwlock-starvation",
        "title": "读多写少场景下读写锁饥饿消除",
        "note_type": "guide",
        "tags": ["concurrency", "locking", "latency"],
        "aliases": ["fair rwlock", "写饥饿"],
        "summary": "避免持续到达的读请求无限抢占导致写线程长时间无法进入临界区。",
        "query_category": "bilingual_concept",
        "query": "read-heavy 负载下 fair RWLock 怎么防止 writer starvation 写线程饿死",
        "body": """## 现象描述

规则引擎在每秒数千次配置读取下采用读优先共享锁，后台热更新配置尝试获取写锁时等待超过十余秒，最终造成规则长时间未生效。

## 改进手段

- 替换为写优先或公平队列型读写锁（FIFO waiter queue）：一旦有写者排队，后续新来的读者必须排在写者之后，确保写者可在有限时间内取得独占权。
- 对于体积小于 1MB 的只读快照配置，优先使用 **Copy-on-Write + 原子指针交换（RCU 思路）**，让读路径彻底无锁、写路径离线构造新版本。""",
    },
    {
        "project": "alpha-core",
        "slug": "saga-compensation",
        "title": "长周期履约流程 Saga 逆向编排规范",
        "note_type": "design",
        "tags": ["distributed-tx", "saga", "workflow"],
        "aliases": ["Saga 补偿", "编排模式"],
        "summary": "定义多步骤异步流程在部分失败时按严格逆序执行可重试补偿的操作契约。",
        "query_category": "bilingual_concept",
        "query": "distributed Saga choreography 中途失败怎么保证 compensation 顺序不乱",
        "body": """## 核心取舍

纯事件编舞（choreography）在步骤超过 4 个后极易出现隐式依赖环与补偿竞态。关键履约链路建议改为带持久化状态表的轻量编排器（orchestration），但仍保留每步本地事务自治。

## 逆向执行约束

- 每个正向步骤 `S_i` 必须登记对应的幂等补偿动作 `C_i`，并在状态机记录已确认完成的栈帧。
- 若第 `k` 步终态失败，严格按 `C_{k-1} -> C_{k-2} -> ... -> C_1` 逆序推进；每步补偿允许无限安全重试并设置死信人工介入告警。
- 区分“可撤回的中间态”与“不可逆外部副作用（如短信发送）”，不可逆动作务必置于 Pivot Transaction 之后。""",
    },
    {
        "project": "alpha-core",
        "slug": "sqlite-snapshot-isolation",
        "title": "ADR-028 本地库一致快照导出与校验",
        "note_type": "adr",
        "tags": ["sqlite", "backup", "snapshot"],
        "aliases": ["VACUUM INTO", "一致性备份"],
        "summary": "利用事务级紧凑导出与原子替换在不中断读取的情况下生成可校验副本。",
        "query_category": "bilingual_concept",
        "query": "不阻塞读流量怎么做 SQLite atomic snapshot 和 checksum 完整性核对",
        "body": """## 禁用做法

严禁直接对活跃运行中的 SQLite 文件执行操作系统文件拷贝：若忽略 `-wal` 侧车或拷贝跨越写页边界，目标副本极大概率损坏且无法通过完整性校验。

## 标准方案

1. 调用 `VACUUM INTO '<tmp_file>'` 生成与当前读视图完全一致且已完成紧凑整理的单文件快照。
2. 计算临时文件流式 SHA-256 摘要，必要时以只读模式执行 `PRAGMA quick_check;` 核验页结构完好。
3. 将临时文件原子重命名替换目标指针文件，下游读取侧采用 `mode=ro&immutable=1` 打开，零侧车污染。""",
    },

    # ==================== BETA-API: exact_ident (7) ====================
    {
        "project": "beta-api",
        "slug": "upstream-next-tries",
        "title": "网关上游失败重连次数安全边界",
        "note_type": "troubleshooting",
        "tags": ["gateway", "nginx", "idempotency"],
        "aliases": ["upstream retry", "非幂等重放"],
        "summary": "约束反向代理在后端超时后自动转投下一节点的行为，避免写请求重复提交。",
        "query_category": "exact_ident",
        "query": "proxy_next_upstream_tries 导致非幂等 POST 被重放",
        "authz_anchor": "ANCHOR_BETA_NEXTTRY_L2M",
        "body": """## 事故表征

合作方投诉创建账单接口在网络抖动时生成了两笔金额相同的单据，下游业务日志显示两次请求的到达时间间隔恰好等于上游读取超时阈值。

## 配置问题

网关对所有路径统一开启了 `proxy_next_upstream error timeout http_502 non_idempotent;` 并设置 `proxy_next_upstream_tries 3;`，导致后端已开始处理但回包稍慢的 `POST` 请求被悄悄转发至另一台实例。

## 修复标准

移除 `non_idempotent` 标记，仅允许 `GET/HEAD/OPTIONS` 或带 `Idempotency-Key` 校验的路由启用 `proxy_next_upstream_tries 2;`。审计标号 `ANCHOR_BETA_NEXTTRY_L2M`。""",
    },
    {
        "project": "beta-api",
        "slug": "ratelimit-header-reset",
        "title": "多租户配额耗尽响应头契约说明",
        "note_type": "reference",
        "tags": ["rate-limit", "headers", "api-contract"],
        "aliases": ["429 退避头", "quota reset"],
        "summary": "定义限流拦截时向客户端下发的剩余配额与窗口重置毫秒时间戳格式。",
        "query_category": "exact_ident",
        "query": "X-Quota-Reset-Epoch-Ms 响应头与 429 退避策略解析",
        "authz_anchor": "ANCHOR_BETA_QRESET_C7X",
        "body": """## 响应头定义

当租户触发 `gw-edge` 滑动窗口配额限制返回 HTTP `429 Too Many Requests` 时，同时附带：

- `X-Quota-Limit`: 当前时间窗总额度
- `X-Quota-Remaining`: 剩余可用次数（耗尽时为 `0`）
- `X-Quota-Reset-Epoch-Ms`: 窗口释放的 UTC 毫秒级 Unix 时间戳
- `Retry-After`: 向上取整的建议等待秒数

## 客户端消费建议

SDK 优先读取 `X-Quota-Reset-Epoch-Ms` 计算精确等待时长并叠加 100–350ms 随机抖动，禁止在收到 429 后立即无间隔自旋重试。标识 `ANCHOR_BETA_QRESET_C7X`。""",
    },
    {
        "project": "beta-api",
        "slug": "oidc-jwks-kid-miss",
        "title": "签名密钥轮换期验签失败排查手册",
        "note_type": "troubleshooting",
        "tags": ["oidc", "jwt", "jwks"],
        "aliases": ["kid miss", "JWKS 刷新"],
        "summary": "处理身份提供方新增签名密钥后网关本地缓存滞后导致的集中 401。",
        "query_category": "exact_ident",
        "query": "ERR_OIDC_KID_UNKNOWN_4018 密钥轮换瞬间鉴权大面积失败",
        "authz_anchor": "ANCHOR_BETA_KID4018_V9P",
        "body": """## 异常表现

`iam-broker` 按季度发布新 RSA 公钥后 2 分钟内，边缘网关大量拦截合法新令牌并返回 `ERR_OIDC_KID_UNKNOWN_4018`。

## 根因定位

网关本地 JWKS 公钥缓存 TTL 设为 1 小时，且遇到未知 `kid` 时未触发受限频保护的异步强制刷新，导致新密钥签发的 JWT 全部验签未命中。

## 修复措施

1. 轮换采用双密钥重叠窗口（提前 24 小时发布新公钥到 `/.well-known/jwks.json`，待完全生效后再切换签发）。
2. 遇到未知 `kid` 触发单飞行（singleflight）拉取且最小冷却间隔为 `15s`，防止恶意伪造 `kid` 打爆上游身份服务。标记 `ANCHOR_BETA_KID4018_V9P`。""",
    },
    {
        "project": "beta-api",
        "slug": "cb-half-open-probes",
        "title": "熔断器半开探测放量参数调优",
        "note_type": "guide",
        "tags": ["circuit-breaker", "resilience", "gateway"],
        "aliases": ["half-open state", "熔断恢复"],
        "summary": "防止故障上游刚进入半开试探期便被过量探测流量再次打垮。",
        "query_category": "exact_ident",
        "query": "breaker_half_open_max_calls 设太高引发恢复期二次熔断",
        "authz_anchor": "ANCHOR_BETA_CBOPEN_N4K",
        "body": """## 调优背景

`gw-partner` 对慢上游熔断冷却 30 秒后转入 `HALF_OPEN`，因 `breaker_half_open_max_calls` 被误配为 `100`，瞬间放行过多并发探测请求导致上游尚未完成预热便再度超时跳闸。

## 推荐基线

```yaml
failure_rate_threshold: 0.40
minimum_number_of_calls: 30
wait_duration_in_open_state_ms: 30000
breaker_half_open_max_calls: 5
```

只有连续探测样本错误率低于 10% 时才允许切回 `CLOSED` 并按慢启动斜率恢复流量。锚点 `ANCHOR_BETA_CBOPEN_N4K`。""",
    },
    {
        "project": "beta-api",
        "slug": "cache-swr-header",
        "title": "边缘响应缓存异步保鲜策略",
        "note_type": "reference",
        "tags": ["http-cache", "cdn", "gateway"],
        "aliases": ["SWR 缓存", "Cache-Control"],
        "summary": "配置陈旧期间后台刷新与按请求头切分缓存键以避免串租户缓存。",
        "query_category": "exact_ident",
        "query": "stale-while-revalidate 配合 Vary 头控制边缘缓存刷新",
        "authz_anchor": "ANCHOR_BETA_SWR45_J8T",
        "body": """## 响应头模板

对于变更不频繁但读取极高的公开配置端点，返回：

```http
Cache-Control: public, max-age=15, stale-while-revalidate=45
Vary: Accept-Encoding, Accept-Language
```

## 安全禁忌

- 包含个人隐私或租户隔离数据的端点严禁使用 `public`，且必须在键策略中显式隔离或声明 `private, no-store`。
- 合理设置 `Vary` 头，切勿将 `User-Agent` 或任意自定义头纳入 `Vary` 造成缓存命中率归零。追踪键 `ANCHOR_BETA_SWR45_J8T`。""",
    },
    {
        "project": "beta-api",
        "slug": "webhook-sig-skew",
        "title": "出站回调签名验签与时钟偏移容限",
        "note_type": "reference",
        "tags": ["webhook", "hmac", "security"],
        "aliases": ["callback signature", "防重放时间窗"],
        "summary": "规范合作伙伴接收 HMAC 回调时的时间戳校验与容忍漂移上限。",
        "query_category": "exact_ident",
        "query": "X-Hook-Timestamp-Skew-Max 超过 300 秒触发回调验签拒绝",
        "authz_anchor": "ANCHOR_BETA_HOOKSKW_D6S",
        "body": """## 签名规范

发送方以 `HMAC-SHA256(secret, timestamp + "." + raw_body)` 计算摘要，并通过 `X-Hook-Signature` 与 `X-Hook-Timestamp` 下发；接收方校验策略受 `X-Hook-Timestamp-Skew-Max` 控制（默认 `300` 秒）。

## 常见误报排查

- 接收端服务器未启用 NTP 校时，时钟快或慢超过 5 分钟导致合法回调被成批丢弃。
- 反序列化后再重新 `JSON.stringify` 会改变空格与键序导致验签失败，必须对原始字节流计算 HMAC。
- 比较摘要必须使用恒定时间函数 `hmac.compare_digest`。编号 `ANCHOR_BETA_HOOKSKW_D6S`。""",
    },
    {
        "project": "beta-api",
        "slug": "api-sunset-header",
        "title": "旧版开放接口退网与过渡通知协议",
        "note_type": "reference",
        "tags": ["api-lifecycle", "versioning", "contract"],
        "aliases": ["Sunset header", "接口下线"],
        "summary": "统一向外部集成方提前公告弃用时间点并在到期后返回结构化迁移指引。",
        "query_category": "exact_ident",
        "query": "ERR_CONTRACT_V1_SUNSET_4102 旧版接口下线迁移窗口通知",
        "authz_anchor": "ANCHOR_BETA_SUNSET_E3Q",
        "body": """## 生命周期阶段

1. **弃用公告期（至少 90 天）**：在响应头附带 `Deprecation: true`、`Sunset: Wed, 30 Jun 2027 23:59:59 GMT` 与 `Link: <https://docs.example.com/v2>; rel="successor-version"`。
2. **软熔断观察期**：每周抽样 1% 流量返回警告统计，并按应用 Key 追踪仍调用 `/v1/` 的存量客户。
3. **正式退网期**：返回 HTTP `410 Gone`，错误码固定为 `ERR_CONTRACT_V1_SUNSET_4102` 并附迁移文档路径。

参考标号 `ANCHOR_BETA_SUNSET_E3Q`。""",
    },
    # ==================== BETA-API: colloquial_zh (7) ====================
    {
        "project": "beta-api",
        "slug": "refresh-token-race",
        "title": "OAuth2 刷新令牌并发旋转容错窗口",
        "note_type": "design",
        "tags": ["oauth2", "token", "mobile"],
        "aliases": ["refresh rotation", "grace window"],
        "summary": "在轮换刷新令牌防盗用的同时，容忍弱网并发标签页带来的短暂重复提交。",
        "query_category": "colloquial_zh",
        "query": "手机端多个页面几乎同时发起续期，结果第二个请求把刚换出来的新登录态踢下线，用户被迫重新登录",
        "body": """## 冲突机制

启用 Refresh Token Rotation 后，每次换票都会作废旧令牌并签发新令牌。但移动端并行请求或弱网重传会导致旧令牌在几十毫秒内被提交两次，安全策略误判为重放盗用并立即吊销整条令牌家族。

## 工程平衡

- 为刚轮换作废的旧令牌保留 `15s–30s` 的宽限重用窗口（Grace Period），窗口内同一客户端再次提交返回同一组已签发新令牌而不吊销会话。
- 超出宽限窗口仍收到旧令牌时，才触发全局会话撤销与安全审计告警。
- 客户端 SDK 层面仍应通过单锁队列合并并发续期请求。""",
    },
    {
        "project": "beta-api",
        "slug": "cache-avalanche-jitter",
        "title": "Redis 缓存键集体过期雪崩防护",
        "note_type": "guide",
        "tags": ["redis", "cache", "stability"],
        "aliases": ["cache avalanche", "TTL 离散化"],
        "summary": "分散批量预热缓存的到期时间，避免整点集体失效瞬间击穿数据库。",
        "query_category": "colloquial_zh",
        "query": "每天整点零五分数据库压力突然冲到平时十倍，怀疑是凌晨那批热点配置同一秒钟全失效了",
        "body": """## 典型成因

离线任务批量导入热点数据时统一设置了固定 `EXPIRE 3600`，导致所有键在整点同时过期，业务读请求在同一秒内全部回源主库。

## 防护措施

1. 在基础 TTL 上叠加随机抖动：`ttl = base_ttl + random.randint(0, base_ttl // 5)`。
2. 核心低频变更字典数据设为永不过期，由后台异步任务按版本滚动刷新。
3. 叠加本地进程级 L1 短缓存（5–15 秒）与熔断降级兜底，极端情况下返回上一版只读快照。""",
    },
    {
        "project": "beta-api",
        "slug": "cache-penetration-bloom",
        "title": "无效 ID 查询穿透缓存保护设计",
        "note_type": "design",
        "tags": ["redis", "cache", "security"],
        "aliases": ["cache penetration", "布隆过滤器"],
        "summary": "前置拦截必然不存在的主键枚举查询，保护底层数据库免受扫描冲击。",
        "query_category": "colloquial_zh",
        "query": "外面有人拿一堆根本不存在的订单号疯狂刷详情接口，缓存挡不住全部打穿到底层库上了",
        "body": """## 问题本质

缓存未命中的合法空结果如果不做记录，每次恶意构造随机键都会绕过缓存直达数据库索引甚至全表扫描。

## 三层防御

1. **格式校验**：入口层校验主键格式、校验位与租户前缀，直接丢弃明显非法的随机串。
2. **空值短缓存**：查库确实不存在时写入占位值 `__NULL__` 并赋予较短过期时间（30–60 秒），防短期重复撞击。
3. **布隆过滤器**：对可枚举规模的大表在网关/缓存层前置维护 Bloom Filter（误差率控制在 0.1% 以内），未命中过滤器立即返回 `404`。""",
    },
    {
        "project": "beta-api",
        "slug": "hot-key-singleflight",
        "title": "热点词条重建并发击穿抑制",
        "note_type": "guide",
        "tags": ["cache", "concurrency", "singleflight"],
        "aliases": ["cache stampede", "互斥回源"],
        "summary": "确保单个超高频缓存键失效瞬间只有一个工作协程负责查库重建。",
        "query_category": "colloquial_zh",
        "query": "某个活动页刚失效的那几毫秒里，几百个请求一窝蜂跑去查库重建同一份数据，把主库直接打慢了",
        "body": """## 现象剖析

不同于大面积同时过期的雪崩，缓存击穿只发生在少数超高 QPS 热点键到期的一瞬间：海量并发同时看到缓存 miss，集体涌向数据库执行相同聚合查询。

## 收敛方案

- **进程内合并**：使用 Singleflight / Request Coalescing，把同一键的并发回源折叠为 1 次查询并扇出结果。
- **逻辑过期异步刷新**：在值对象内部携带 `logical_expire_at` 而物理永不删除，读到逻辑过期时由后台抢占分布式锁异步更新，其余请求先返回旧值。""",
    },
    {
        "project": "beta-api",
        "slug": "cursor-pagination-drift",
        "title": "游标分页与深翻页重复漏项治理",
        "note_type": "adr",
        "tags": ["api-design", "pagination", "sql"],
        "aliases": ["keyset pagination", "游标分页"],
        "summary": "以复合排序锚点取代 offset/limit，消除写入并发时的列表跳行与性能退化。",
        "query_category": "colloquial_zh",
        "query": "用户在列表里往下滑加载下一页的时候，因为中间插了几条新记录，老是看到刚才看过的同一条或者直接漏掉了",
        "body": """## offset 缺陷

传统 `LIMIT 20 OFFSET 4000` 在新记录插入头部时会导致后续页整体后移，从而引发重复条目；同时数据库必须扫描并丢弃前 4000 行，越往后越慢。

## 游标规范

- 采用 `(created_at, id)` 复合键进行 keyset pagination：`WHERE (created_at, id) < (?, ?) ORDER BY created_at DESC, id DESC LIMIT 21`。
- 多取 1 条仅用于计算 `has_more` 标志，返回对客户端不透明的 base64 编码 `next_cursor`。
- 配套建立 `(tenant_id, created_at DESC, id DESC)` 覆盖索引。""",
    },
    {
        "project": "beta-api",
        "slug": "mtls-cert-reload",
        "title": "合作伙伴网关双向证书平滑热更",
        "note_type": "runbook",
        "tags": ["tls", "mtls", "gateway"],
        "aliases": ["certificate rotation", "TLS 热加载"],
        "summary": "规定双向 TLS 认证下新旧 CA 并行信任与无损重加载配置步骤。",
        "query_category": "colloquial_zh",
        "query": "给外部商户换完新加密证书以后没重启网关进程，结果半夜旧证一到期合作方全连不上报握手错",
        "body": """## 常见疏漏

部分网关将信任链文件一次性读入内存，磁盘证书续签脚本覆盖文件后若未发送 reload 信号或未通过动态监听 API 推送，进程会持续校验证书旧副本直至过期断链。

## 操作准则

1. 续签流程必须绑定配置语法预检（`nginx -t` 等）与平滑热重载（`SIGHUP`），并在日志打印当前加载证书指纹与到期日。
2. 换发 CA 期间把新旧根证书拼接进同一 `ca_bundle.pem` 保持双轨兼容 30 天。
3. 监控指标 `tls_cert_remaining_seconds` 小于 14 天时发出工单、小于 3 天时升级电话告警。""",
    },
    {
        "project": "beta-api",
        "slug": "money-precision-json",
        "title": "对外契约金额字段序列化规范",
        "note_type": "reference",
        "tags": ["api-contract", "json", "finance"],
        "aliases": ["floating point", "decimal string"],
        "summary": "禁止以 IEEE-754 浮点数传输货币金额，消除跨语言解析精度漂移。",
        "query_category": "colloquial_zh",
        "query": "前端拿到接口返回的订单价格以后一做加减法就多出一串小数零零一，对账差了几分钱怎么改契约",
        "body": """## 失真来源

JSON 数值在 JavaScript 等客户端中默认按双精度浮点解析，`0.1 + 0.2` 会产生 `0.30000000000000004`，且超过 `2^53 - 1` 的大额整型也会丢失末位精度。

## 契约标准

- 所有金额字段统一采用 **最小货币单位整数 + 币种代码**（如 `amount_minor: "12990"`, `currency: "CNY"`），或带固定小数位的十进制字符串（`"129.90"`）。
- 服务端计算全程使用 `Decimal` 或定点整数，严禁出现 `float` 参与加减乘除。
- 涉及舍入策略时在接口文档显式注明采用 `ROUND_HALF_EVEN` 或向下截断。""",
    },
    # ==================== BETA-API: bilingual_concept (7) ====================
    {
        "project": "beta-api",
        "slug": "token-vs-leaky-bucket",
        "title": "网关限流算法选型与突发流量控制",
        "note_type": "adr",
        "tags": ["rate-limit", "algorithm", "gateway"],
        "aliases": ["token bucket", "leaky bucket"],
        "summary": "对比令牌桶与漏桶在短时突发容忍度、下游平滑保护和内存开销上的差异。",
        "query_category": "bilingual_concept",
        "query": "token bucket 和 leaky bucket 在允许 burst 流量与平滑出站上的 trade-off",
        "body": """## 对比结论

- **令牌桶（Token Bucket）**：允许桶内积累空闲令牌，短时 burst 请求可以立即通过，适合面向终端用户的交互型 API。
- **漏桶（Leaky Bucket）**：以恒定速率向外放行，多余请求排队或丢弃，适合保护对抖动极敏感的下游结算通道或第三方接口。
- **滑动窗口计数（Sliding Window）**：内存占用小且消除固定窗口临界点双倍放行问题，是分布式网关租户日配额首选。

## 组合实践

对外入口使用令牌桶容忍合理突发，调用脆弱上游的出口队列叠加漏桶削峰。""",
    },
    {
        "project": "beta-api",
        "slug": "oauth-pkce-public-client",
        "title": "公开客户端授权码截获防护方案",
        "note_type": "design",
        "tags": ["oauth2", "pkce", "security"],
        "aliases": ["code_verifier", "authorization code"],
        "summary": "通过动态摘要挑战阻止恶意应用劫持回调地址中的授权码换取令牌。",
        "query_category": "bilingual_concept",
        "query": "SPA 和移动原生 App 做 OAuth2 登录为什么要强制启用 PKCE code_challenge",
        "body": """## 风险场景

单页应用与移动端原生 App 均属于无法安全保存 `client_secret` 的公开客户端（public client）。一旦操作系统自定义 Scheme 被恶意软件注册截获授权码，攻击者就能冒充换取访问令牌。

## PKCE 流程约束

1. 客户端每次发起登录随机生成高熵 `code_verifier`，计算 `SHA-256 + Base64URL` 得到 `code_challenge` 并随 `/authorize` 提交。
2. 授权服务端临时绑定 `code_challenge` 与 `code_challenge_method=S256`（禁用明文 `plain`）。
3. `/token` 换票时客户端补交原始 `code_verifier`，服务端校验摘要一致才签发令牌。""",
    },
    {
        "project": "beta-api",
        "slug": "rfc9457-problem-json",
        "title": "统一错误响应体与客户端契约治理",
        "note_type": "reference",
        "tags": ["rest", "error-handling", "rfc9457"],
        "aliases": ["problem+json", "错误码规范"],
        "summary": "采用标准媒体类型与机器可读字段替代五花八门的自定义错误 JSON。",
        "query_category": "bilingual_concept",
        "query": "用 RFC 9457 Problem Details 标准化 REST API 4xx/5xx error schema",
        "body": """## 响应格式

所有 4xx 与 5xx 响应返回 `Content-Type: application/problem+json`：

```json
{
  "type": "https://errors.example.com/quota-exceeded",
  "title": "Tenant quota exceeded",
  "status": 429,
  "detail": "Monthly call allowance reached",
  "instance": "/v2/orders/sync",
  "trace_id": "00-4bf92f3577b34da6a3ce929d0e0e4736-00"
}
```

## 约束要求

- `detail` 面向排障者简洁准确，绝不泄漏 SQL 原文、内部堆栈、密钥片段或本地绝对路径。
- 业务分支判断依赖稳定的 `type` 或扩展 `code` 字段，不得解析人类可读文案做正则匹配。""",
    },
    {
        "project": "beta-api",
        "slug": "adaptive-concurrency",
        "title": "网关自适应并发限制与排队控制",
        "note_type": "design",
        "tags": ["rate-limit", "concurrency", "littles-law"],
        "aliases": ["Vegas limiter", "自适应限流"],
        "summary": "依据实时往返时延动态调节在途请求上限，取代僵化的静态 QPS 阈值。",
        "query_category": "bilingual_concept",
        "query": "固定 QPS 限流不够用时怎么基于 RTT 和 inflight 做 adaptive concurrency limiting",
        "body": """## 静态阈值痛点

机器扩缩容或混合轻重接口时，固定 QPS 阈值要么在低峰误杀正常请求，要么在慢 SQL 拉高时放进过多并发导致队列雪崩。

## 动态调控思路

基于利特尔法则（Little's Law: `L = λ × W`）持续采样最小基准往返耗时 `min_rtt` 与近期 `p90_rtt`：

- 当排队导致 RTT 显著偏离基准时，逐步收紧最大 `inflight` 上限（乘性下降或扣减步长）。
- 当 RTT 平稳贴近基准且无丢包时，缓步增加探测额度。
- 超出在途上限的请求立即快速失败（fail-fast）并返回 `503` 与退避提示，保护核心进程响应性。""",
    },
    {
        "project": "beta-api",
        "slug": "dual-write-cache-invalidation",
        "title": "数据库与远端缓存一致性更新协议",
        "note_type": "adr",
        "tags": ["cache", "consistency", "redis"],
        "aliases": ["cache-aside", "delayed double delete"],
        "summary": "分析旁路缓存下先更新数据库再删除缓存及延迟双删的时序竞争边界。",
        "query_category": "bilingual_concept",
        "query": "cache-aside 下先写库再删缓存还是 delayed double delete 防 stale data",
        "body": """## 推荐顺序

默认采用 **Cache-Aside：先更新数据库 -> 提交事务 -> 删除缓存键**。若改成先删缓存再写库，并发读请求极易在写提交前把旧值回填并长期驻留。

## 残留竞态治理

极低概率下，慢读请求在缓存失效后读到旧值，直到写库并删缓存完成才回填脏数据。补救方案：

- 为所有热点键设置合理的兜底物理过期时间（如 5–15 分钟）。
- 强一致性要求更高的配置键可在写提交后通过延迟队列执行一次 **delayed double delete**（间隔 500ms）或基于 binlog/CDC 异步淘汰。""",
    },
    {
        "project": "beta-api",
        "slug": "dpop-sender-constrained",
        "title": "高敏接口防令牌重放绑定规范",
        "note_type": "design",
        "tags": ["oauth2", "dpop", "security"],
        "aliases": ["RFC 9449", "proof-of-possession"],
        "summary": "将访问令牌与客户端非对称私钥签名绑定，阻断裸 Bearer 令牌异地盗用。",
        "query_category": "bilingual_concept",
        "query": "access token 泄露后怎么借助 DPoP proof 限制 sender-constrained 重放攻击",
        "body": """## Bearer 隐患

传统 Bearer Token 持票即用，一旦在代理日志或终端内存中泄露，攻击者可在任意设备重放访问受保护 API。

## 绑定校验要点

1. 客户端每次请求生成短期 `DPoP` JWT 签名头，声明 `htm`（HTTP 方法）、`htu`（目标 URI）、`jti`（防重放随机串）、`iat` 与 `ath`（访问令牌哈希）。
2. 资源服务端提取 `DPoP` 公钥指纹 `jkt` 并比对令牌载荷中 `cnf.jkt` 是否完全一致。
3. 配合短期服务端 `DPoP-Nonce` 与 `jti` 去重缓存，阻止同一签名证明在窗口内被二次复用。""",
    },
    {
        "project": "beta-api",
        "slug": "openapi-breaking-compat",
        "title": "API 契约演进向后兼容审查清单",
        "note_type": "guide",
        "tags": ["openapi", "contract", "governance"],
        "aliases": ["breaking change", "契约门禁"],
        "summary": "在 CI 合并前拦截破坏老版本客户端解析的反序列化兼容变更。",
        "query_category": "bilingual_concept",
        "query": "OpenAPI spec 新增 enum 值或收紧 required 字段时的 backward compatibility 风险",
        "body": """## 高危变更清单

- 删除字段、修改字段类型、重命名 JSON 键或把可选参数提升为必填（`required`）。
- 收紧校验约束（如缩小字符串最大长度或收窄数值区间）。
- 在响应中向强类型客户端使用的 `enum` 添加新取值而未提前约定兜底未知枚举分支。

## 流水线门禁

在 PR 阶段执行契约差异比对，发现破坏性改动必须升级主版本号（如 `/v2/`）或经过兼容过渡期评审；文档示例与生成 SDK 同步校验。""",
    },

    # ==================== GAMMA-OPS: exact_ident (5) ====================
    {
        "project": "gamma-ops",
        "slug": "k8s-termination-grace",
        "title": "容器优雅退出宽限时长对齐规范",
        "note_type": "troubleshooting",
        "tags": ["kubernetes", "lifecycle", "shutdown"],
        "aliases": ["SIGKILL", "preStop"],
        "summary": "修复宽限期小于前置等待脚本导致的请求硬截断与未 flush 日志丢失。",
        "query_category": "exact_ident",
        "query": "terminationGracePeriodSeconds 小于 preStop sleep 导致 SIGKILL",
        "authz_anchor": "ANCHOR_GAMMA_GRACE_B5N",
        "body": """## 现象与原因

发布时总有少量在途请求被重置连接且退出清理钩子未打印日志。检查 Manifest 发现 `preStop` 执行了 `sleep 25`，而 `terminationGracePeriodSeconds` 仍沿用默认值 `30`，留给进程处理 SIGTERM 的实际窗口只剩 5 秒，随后直接遭 `SIGKILL` 强杀。

## 正确公式

`terminationGracePeriodSeconds >= preStop_duration + max_inflight_request_drain + buffer(10s)`。例如 `preStop` 等待 15 秒、最长请求 20 秒，则配置 `terminationGracePeriodSeconds: 45`。核验标号 `ANCHOR_GAMMA_GRACE_B5N`。""",
    },
    {
        "project": "gamma-ops",
        "slug": "prom-cardinality-err",
        "title": "指标采集高基数标签膨胀防护指南",
        "note_type": "troubleshooting",
        "tags": ["prometheus", "observability", "memory"],
        "aliases": ["high cardinality", "TSDB OOM"],
        "summary": "治理将请求 ID、用户 ID 或原始路径塞入监控标签导致的时序爆炸。",
        "query_category": "exact_ident",
        "query": "METRIC_CARDINALITY_CAP_9003 高基数 label 打爆时序库内存",
        "authz_anchor": "ANCHOR_GAMMA_CARD9003_F8W",
        "body": """## 告警特征

`obs-ingest` 触发限流熔断并记录错误码 `METRIC_CARDINALITY_CAP_9003`，同时抓取端内存占用激增并伴随查询超时。

## 根因定位

某中间件误将未归一化的 URL 路径（含订单 UUID）写入 `http_requests_total` 的 `path` 标签，10 分钟内产生数十万条活跃时间序列（Series）。

## 修复要求

- 标签取值必须是有界枚举（如路由模板 `/v2/orders/:id`、状态码段 `2xx/4xx/5xx`）。
- 细粒度个体 ID 只能写入结构化日志或 Trace Span Attribute / Exemplar。
- 在采集网关配置 `sample_limit` 与基数告警阈值，触发 `METRIC_CARDINALITY_CAP_9003` 时自动丢弃异常标签。锚点 `ANCHOR_GAMMA_CARD9003_F8W`。""",
    },
    {
        "project": "gamma-ops",
        "slug": "pdb-min-available",
        "title": "节点排空阻塞与中断预算配置修正",
        "note_type": "runbook",
        "tags": ["kubernetes", "pdb", "maintenance"],
        "aliases": ["PodDisruptionBudget", "drain blocked"],
        "summary": "解决单副本或全量可用预算配置导致集群升级时驱逐节点无限等待。",
        "query_category": "exact_ident",
        "query": "PDB_DRAIN_BLOCKED_7041 节点驱逐卡死与 minAvailable 配置",
        "authz_anchor": "ANCHOR_GAMMA_PDB7041_Q1R",
        "body": """## 故障说明

集群维护窗口运行 `kubectl drain` 时报错 `PDB_DRAIN_BLOCKED_7041`，节点处于 `SchedulingDisabled` 超过 40 分钟无法推进。

## 原因排查

对应无状态服务副本数 `replicas: 2`，而 `PodDisruptionBudget` 同时声明了 `minAvailable: 2`（等效 `maxUnavailable: 0`），使得任何自愿驱逐操作都无法满足条件。

## 规范修正

- 对多副本服务优先使用 `maxUnavailable: 1` 或 `minAvailable: 50%`；禁止为生产核心 Deployment 配置 `maxUnavailable: 0`。
- 单副本测试工作负载不应挂载阻塞型 PDB。演练编号 `ANCHOR_GAMMA_PDB7041_Q1R`。""",
    },
    {
        "project": "gamma-ops",
        "slug": "otel-tail-sampling",
        "title": "分布式链路尾部采样等待窗口调优",
        "note_type": "guide",
        "tags": ["opentelemetry", "tracing", "observability"],
        "aliases": ["tail sampling", "Collector 配置"],
        "summary": "合理设定采集器缓冲决策窗口，避免跨服务慢调用错误链路在收尾前被误丢。",
        "query_category": "exact_ident",
        "query": "tail_sampling_decision_wait 过短造成错误链路 trace 提前丢弃",
        "authz_anchor": "ANCHOR_GAMMA_OTELW_Y6K",
        "body": """## 问题现象

线上报警捕获到 `500` 错误及 `trace_id`，但在追踪后端检索不到对应的完整 Span 树。

## 参数分析

Collector 尾部采样配置了 `tail_sampling_decision_wait: 2s`，而下游慢调用或异步回调在第 6 秒才抛出异常。决策窗口到期时只看到前半段正常 Span，系统按 1% 普通流量规则丢弃了整条链路。

## 调整方案

- 按业务 p99.9 端到端时长设置 `tail_sampling_decision_wait: 15s`，并同步评估内存缓冲上限 `num_traces`。
- 按 `trace_id` 对上游网关到采样器做一致性哈希路由，确保同一链路的全部 Span 落入同一 Collector 副本。标号 `ANCHOR_GAMMA_OTELW_Y6K`。""",
    },
    {
        "project": "gamma-ops",
        "slug": "dr-rto-gate",
        "title": "灾备演练恢复校验阻断处理手册",
        "note_type": "runbook",
        "tags": ["disaster-recovery", "backup", "verification"],
        "aliases": ["backup checksum", "冷备恢复"],
        "summary": "规范冷备快照恢复后摘要不一致时的止损隔离与重拉步骤。",
        "query_category": "exact_ident",
        "query": "DR_DRILL_CHECKSUM_FAIL_8802 冷备快照恢复哈希不一致阻断",
        "authz_anchor": "ANCHOR_GAMMA_DR8802_U4Z",
        "body": """## 阻断机制

`dr-controller` 在沙箱完成备份解包后会逐文件比对清单中的 SHA-256 哈希；任一分块不匹配即触发 `DR_DRILL_CHECKSUM_FAIL_8802` 并终止切换流程，绝不把损坏快照推向流量。

## 排查清单

1. 核查对象存储分片下载是否出现截断或未校验 `Content-Length`。
2. 对比源端上传 manifest 的快照 `(epoch, seq)` 与归档时间点，排查跨日清理任务误删中间增量文件。
3. 回退选取上一份已验证通过的历史基线，并补录故障工单要求 24 小时内重跑恢复校验。锚点 `ANCHOR_GAMMA_DR8802_U4Z`。""",
    },
    # ==================== GAMMA-OPS: colloquial_zh (5) ====================
    {
        "project": "gamma-ops",
        "slug": "liveness-cascade-kill",
        "title": "Kubernetes 存活探针与依赖解耦原则",
        "note_type": "adr",
        "tags": ["kubernetes", "probes", "reliability"],
        "aliases": ["liveness probe", "级联重启"],
        "summary": "区分存活检查与就绪检查边界，严禁将外部数据库/缓存可用性接入存活探针。",
        "query_category": "colloquial_zh",
        "query": "下游缓存抖了几秒，结果业务容器自己的健康检查跟着判死，集群不停重启本来还能撑住的实例越搞越雪崩",
        "body": """## 设计反模式

把外部 Redis、消息队列或下游 HTTP 探活逻辑放进 `livenessProbe` 后，一旦依赖组件短暂不可用，所有健康但暂时受阻的 Pod 会被同时判死重启，把局部降级放大成全量冷启动风暴。

## 正确边界

- `livenessProbe` 只检查 **本进程自身是否死锁或事件循环假死**（轻量内存状态端点），绝不穿透查外部依赖。
- `readinessProbe` 负责决定是否从 Service 摘除流量，可适当检测关键本地连接状态，但需配置合理的 `failureThreshold` 防止抖动反复摘挂。""",
    },
    {
        "project": "gamma-ops",
        "slug": "alert-fatigue-burnrate",
        "title": "多窗口错误预算告警降噪方案",
        "note_type": "guide",
        "tags": ["alerting", "oncall", "slo"],
        "aliases": ["alert fatigue", "值班降噪"],
        "summary": "将瞬时毛刺类 cause-based 告警迁移为面向用户体验与持续时间的分级通知。",
        "query_category": "colloquial_zh",
        "query": "值班同学半夜老是被一闪而过的毛刺短信吵醒，白天看大盘其实早就自己恢复了，怎么按真正影响用户来喊人",
        "body": """## 告警疲劳诱因

直接按单机 CPU 飙高、单次 5xx 尖峰或 1 分钟短窗口阈值发送短信/电话，会产生大量自动恢复的无效噪声，削弱值班人员对真正故障的敏感度。

## 分级重构

1. **P0 即时呼叫（Page）**：仅面向用户可见的核心成功率/延迟症状，且短长双窗口同时异常才触发。
2. **P1 工作时段工单（Ticket）**：缓慢耗尽预算的趋势性问题或冗余节点减员，异步进队列次日处理。
3. **仅看板记录**：单机资源波动与可自动愈合事件仅留指标记录与抑制规则，每季度清理 30 天内零动作规则。""",
    },
    {
        "project": "gamma-ops",
        "slug": "slow-startup-probe",
        "title": "慢启动服务初始化宽限窗口配置",
        "note_type": "troubleshooting",
        "tags": ["kubernetes", "probes", "startup"],
        "aliases": ["startupProbe", "启动死循环"],
        "summary": "保护需要加载大模型或字典文件的应用不被存活探针误杀陷入 CrashLoopBackOff。",
        "query_category": "colloquial_zh",
        "query": "新发版的应用本地加载词典和预热模型要两分钟，每次刚拉起来还没就绪就被集群强行杀掉陷入死循环",
        "body": """## 典型误配

若未配置独立的启动探针，而 `livenessProbe` 的 `initialDelaySeconds + periodSeconds * failureThreshold` 小于实际冷启耗时，容器就会在加载第 90 秒时被反复 SIGTERM 重启。

## 解决方案

引入独立的 `startupProbe` 接管初始化阶段，待其首次成功后才会激活 `livenessProbe` 与 `readinessProbe`：

```yaml
startupProbe:
  httpGet: { path: /healthz/live, port: 8080 }
  periodSeconds: 5
  failureThreshold: 36  # 最长容忍 180 秒冷启动
```

同时避免盲目拉大 `livenessProbe` 超时时间，保证运行期真实死锁仍能被快速发现。""",
    },
    {
        "project": "gamma-ops",
        "slug": "canary-rollback-gate",
        "title": "渐进发布异常自动回滚门禁",
        "note_type": "design",
        "tags": ["cicd", "canary", "rollback"],
        "aliases": ["金丝雀发布", "自动回滚"],
        "summary": "基于基线对照指标在小流量阶段自动熔断并切回稳定版本。",
        "query_category": "colloquial_zh",
        "query": "小流量放了百分之五上去发现报错比例涨了，但是人工盯着看板反应慢，差点放大到全量才拉回来",
        "body": """## 门禁逻辑

发布编排按 `5% -> 25% -> 50% -> 100%` 阶梯放量，每个阶段强制停留 `5 分钟` 观察期并比对金丝雀组与基线组：

- 5xx 错误率相对增幅超过 `0.5%` 或 p99 延迟高于基线 `30%` 且样本量 `>= 200`：自动暂停放量并切回前一稳定 ReplicaSet。
- 若基线指标缺失或采集器断流，采用 fail-closed 策略冻结发布等待人工确认。
- 回滚完成后自动保存现场日志快照与镜像摘要供复盘。""",
    },
    {
        "project": "gamma-ops",
        "slug": "capacity-disk-iops",
        "title": "写密集节点磁盘吞吐与容量水位估算",
        "note_type": "guide",
        "tags": ["capacity", "storage", "iops"],
        "aliases": ["disk IOPS", "容量规划"],
        "summary": "核算 WAL 写入、压实合并与峰值并发下的存储带宽及队列深度冗余。",
        "query_category": "colloquial_zh",
        "query": "CPU 才跑了三成，可是大促一压测延迟直线起飞，查监控发现落盘队列全堵满了得提前算好硬盘冗余",
        "body": """## 瓶颈特征

CPU 利用率偏低而请求耗时陡增，监控中 `node_disk_io_time_seconds_total` 接近 100%、`await` 跃升至数十毫秒且进程大量处于 `D` 不可中断睡眠态。

## 估算公式

- 峰值所需 IOPS = `(业务写 TPS × 单写平均刷盘次数 + 后台 Compaction/Backup 放大系数) × 1.5 安全余量`。
- 存储空间预留：活跃数据 + 预写日志保留上限 + 快照临时副本 + 至少 25% SSD 磨损均衡/防写放大余量。
- 压测必须模拟真实数据体量与持续写入 20 分钟以上，防止仅测出操作系统页缓存假象。""",
    },
    # ==================== GAMMA-OPS: bilingual_concept (5) ====================
    {
        "project": "gamma-ops",
        "slug": "prestop-rolling-502",
        "title": "滚动发版零中断摘流时序手册",
        "note_type": "runbook",
        "tags": ["kubernetes", "deployment", "zero-downtime"],
        "aliases": ["rolling update", "Endpoint sync"],
        "summary": "协调控制面端点传播延迟与容器停机顺序，消除滚动替换时的瞬时 502。",
        "query_category": "bilingual_concept",
        "query": "K8s rolling update 时优雅下线防止 Endpoint 异步摘除产生 502 Bad Gateway",
        "body": """## 竞争时序

Pod 被标记 `Terminating` 后，API Server 并行执行两件事：向 kubelet 下发 `SIGTERM` 与更新 `EndpointSlice` 通知网关/kube-proxy 摘除 IP。若进程瞬间关闭监听端口，尚未知情的上游网关就会把新流量打进已拒绝连接的旧实例。

## 标准时序

1. 在 `lifecycle.preStop` 中配置 `sleep 10`（覆盖控制面规则同步与长连接摘流传播时间）。
2. 等待期间保持旧进程继续正常处理已路由请求，但 `readinessProbe` 同步返回未就绪。
3. 随后才处理 `SIGTERM` 关闭监听套接字、排空在途请求并冲刷遥测缓冲。""",
    },
    {
        "project": "gamma-ops",
        "slug": "slo-multi-window-burn",
        "title": "SLO 误差预算与多窗口燃烧率定义",
        "note_type": "reference",
        "tags": ["slo", "alerting", "reliability"],
        "aliases": ["burn rate", "error budget"],
        "summary": "结合长短滑动窗口消耗速率量化故障紧迫程度，兼顾检出速度与低误报。",
        "query_category": "bilingual_concept",
        "query": "基于 SLO error budget 的 multi-window burn rate 分级 page 和 ticket",
        "body": """## 预算定义

假设 30 天可用性 SLO 为 `99.9%`，则总误差预算为 `0.1%`（约 43.2 分钟等效全挂）。燃烧率 `1x` 代表恰好 30 天耗尽预算。

## 双窗口分级矩阵

| 严重级别 | 长/短窗口 | 燃烧率阈值 | 预算消耗 | 响应渠道 |
|---|---|---|---|---|
| 紧急 Page | `1h / 5m` | `14.4x` | 2% | 立即电话呼叫 |
| 高优 Page | `6h / 30m` | `6.0x` | 5% | 值班告警群+呼醒 |
| 缓升 Ticket | `3d / 6h` | `1.0x` | 10% | 工作日工单 |

只有长短窗口同时越线才触发，有效过滤已结束的短时毛刺。""",
    },
    {
        "project": "gamma-ops",
        "slug": "supply-chain-sbom",
        "title": "制品签名与可复现构建流水线",
        "note_type": "guide",
        "tags": ["cicd", "security", "sbom"],
        "aliases": ["attestation", "供应链安全"],
        "summary": "通过锁依赖哈希、输出物料清单与签发构建溯源证明保障发布制品可信。",
        "query_category": "bilingual_concept",
        "query": "CI pipeline 里如何生成 SBOM 并做 provenance attestation 防供应链篡改",
        "body": """## 核心环节

1. **锁文件构建**：禁止未锁哈希的浮动依赖解析，构建步骤使用只读隔离环境与固定基础镜像 digest。
2. **SBOM 输出**：打包阶段自动生成 CycloneDX / SPDX 格式软件物料清单，扫描高危漏洞并随制品一同归档。
3. **溯源签名**：使用短期身份凭证对制品哈希与构建元数据签发 provenance attestation，生产部署准入控制器验签失败一律拒绝拉起。""",
    },
    {
        "project": "gamma-ops",
        "slug": "hpa-stabilization",
        "title": "弹性伸缩防抖动与冷启预留策略",
        "note_type": "guide",
        "tags": ["kubernetes", "hpa", "autoscaling"],
        "aliases": ["stabilizationWindowSeconds", "缩容防抖"],
        "summary": "配置非对称扩缩容速率窗口，避免流量小幅波动导致副本反复创建销毁。",
        "query_category": "bilingual_concept",
        "query": "HPA scaleDown stabilizationWindowSeconds 调参避免流量波谷频繁缩容 thrashing",
        "body": """## 非对称原则

流量上涨要快速响应，流量回落必须保守确认：

```yaml
behavior:
  scaleUp:
    stabilizationWindowSeconds: 30
    policies:
      - { type: Percent, value: 100, periodSeconds: 60 }
  scaleDown:
    stabilizationWindowSeconds: 300
    policies:
      - { type: Percent, value: 20, periodSeconds: 120 }
```

## 配合要求

目标 CPU 水位维持 `60%–65%` 而非 `85%`，为容器调度、镜像拉取和预热窗口留足缓冲，防止波峰突袭时无余量承接。""",
    },
    {
        "project": "gamma-ops",
        "slug": "game-day-rpo-rto",
        "title": "季度跨可用区故障切换演练总结",
        "note_type": "postmortem",
        "tags": ["disaster-recovery", "gameday", "dns"],
        "aliases": ["RPO RTO", "AZ failover"],
        "summary": "记录模拟主可用区失联时的实测恢复指标与 DNS 缓存滞留改进项。",
        "query_category": "bilingual_concept",
        "query": "AZ 故障 game day 演练下实测 RPO/RTO 和 DNS failover TTL 收敛耗时",
        "body": """## 演练参数

按季度在准生产环境执行断网切换演练，预设目标 `RPO <= 30s`、`RTO <= 10m`。

## 实测结果与短板

- 数据副本追平耗时 4.2 秒（RPO 达标）；控制面提升备区主节点耗时 2 分 15 秒。
- 发现某遗留客户端未遵守 `TTL=30s` 强制缓存了 15 分钟旧解析记录，导致部分边缘流量未能及时收敛至备区。

## 后续整改

升级客户端 DNS 缓存上限为 30 秒，并给核心入口增设基于健康检查的全局任播/负载均衡摘流，复测整体 RTO 稳定在 4 分 10 秒以内。""",
    },
]

# ---------------------------------------------------------------------------
# 240 domain-authentic confusable neighbor & background notes
# (96 alpha-core, 79 beta-api, 65 gamma-ops)
# Carefully avoid copying any authz_anchor or target unique error code.
# ---------------------------------------------------------------------------

SIBLING_TOPICS: dict[str, list[dict[str, Any]]] = {
    "alpha-core": [
        {"domain": "微服务排障", "slug": "grpc-deadline", "title": "gRPC 上下文截止时间传递排查", "tags": ["grpc", "timeout"], "note_type": "troubleshooting", "idents": ["grpc-timeout", "DEADLINE_EXCEEDED", "context.WithTimeout"], "concepts": ["截止时间预算", "跨服务透传", "僵尸查询清理"]},
        {"domain": "微服务排障", "slug": "dns-cache-pin", "title": "JVM 与 Go 服务 DNS 缓存僵死治理", "tags": ["dns", "networking"], "note_type": "troubleshooting", "idents": ["networkaddress.cache.ttl", "ndots:5", "SERVFAIL"], "concepts": ["长连接旧 IP", "容器解析超时", "短 TTL 刷新"]},
        {"domain": "微服务排障", "slug": "threadpool-queue", "title": "业务线程池队列堆积诊断", "tags": ["concurrency", "pool"], "note_type": "troubleshooting", "idents": ["max_worker_threads", "queue_capacity", "RejectedExecution"], "concepts": ["有界队列背压", "阻塞 IO 隔离", "核心线程饥饿"]},
        {"domain": "微服务排障", "slug": "oom-native-mem", "title": "容器堆外内存缓慢泄漏排查", "tags": ["memory", "oom"], "note_type": "troubleshooting", "idents": ["direct_memory_limit", "RSS_bytes", "jemalloc_prof"], "concepts": ["DirectBuffer 释放", "cgroup OOMKill", "页表碎片"]},
        {"domain": "微服务排障", "slug": "serde-drift", "title": "Protobuf 字段编号复用事故复盘", "tags": ["protobuf", "schema"], "note_type": "postmortem", "idents": ["reserved_tag", "wire_type", "unknown_fields"], "concepts": ["二进制兼容", "字段废弃保留", "灰度解码异常"]},
        {"domain": "微服务排障", "slug": "http-conn-leak", "title": "异步 HTTP 客户端响应体未关闭泄漏", "tags": ["http", "leak"], "note_type": "troubleshooting", "idents": ["max_keepalive_connections", "CLOSE_WAIT", "pool_timeout"], "concepts": ["连接无法归还", "半关闭套接字", "上下文管理器"]},
        {"domain": "微服务排障", "slug": "clock-jump-ntp", "title": "虚拟机时钟回拨导致分布式 ID 冲突", "tags": ["time", "snowflake"], "note_type": "postmortem", "idents": ["CLOCK_MONOTONIC", "NTP_slewing", "max_drift_ms"], "concepts": ["雪花序列回退", "单调时钟约束", "租赁续期异常"]},
        {"domain": "微服务排障", "slug": "fanout-latency", "title": "并行扇出聚合长尾放大控制", "tags": ["latency", "aggregation"], "note_type": "guide", "idents": ["hedged_request_ms", "partial_fallback", "scatter_gather"], "concepts": ["对冲请求", "部分降级返回", "尾部百分位叠加"]},
        {"domain": "架构 ADR", "slug": "event-sourcing-snap", "title": "事件溯源聚合根快照压缩策略", "tags": ["event-sourcing", "adr"], "note_type": "adr", "idents": ["snapshot_interval_events", "aggregate_version", "replay_ms"], "concepts": ["重放开销控制", "不可变日志", "投影重建"]},
        {"domain": "架构 ADR", "slug": "shard-key-hot", "title": "大租户分片键倾斜治理方案", "tags": ["sharding", "adr"], "note_type": "adr", "idents": ["hash_salt_bucket", "tenant_shard_map", "rebalance_rate"], "concepts": ["一致性哈希", "热点打散", "跨分片查询限制"]},
        {"domain": "架构 ADR", "slug": "hexagonal-ports", "title": "核心域六边形端口适配器分层", "tags": ["architecture", "adr"], "note_type": "adr", "idents": ["PortInterface", "StorageAdapter", "DomainEvent"], "concepts": ["依赖倒置", "单测替身解耦", "存储可替换"]},
        {"domain": "架构 ADR", "slug": "cdc-debezium", "title": "逻辑复制槽变更捕获消费约束", "tags": ["cdc", "postgresql"], "note_type": "adr", "idents": ["max_slot_wal_keep_size", "pg_replication_slots", "lsn_flush"], "concepts": ["槽滞留磁盘保护", "变更流顺序", "重放幂等"]},
        {"domain": "架构 ADR", "slug": "read-replica-route", "title": "多从库读写路由与延迟剔除", "tags": ["postgresql", "replica"], "note_type": "design", "idents": ["max_replay_lag_ms", "pg_last_xact_replay_timestamp", "read_after_write"], "concepts": ["副本延迟摘除", "强一致回源", "负载均衡权重"]},
        {"domain": "架构 ADR", "slug": "config-reload-rcu", "title": "无锁只读配置快照热加载", "tags": ["concurrency", "config"], "note_type": "design", "idents": ["atomic_ptr_swap", "schema_checksum", "rollback_version"], "concepts": ["双缓冲切换", "零锁读取", "校验后生效"]},
        {"domain": "分布式事务", "slug": "advisory-lock-job", "title": "定时任务会话级咨询锁防重", "tags": ["postgresql", "locking"], "note_type": "guide", "idents": ["pg_try_advisory_lock", "lock_key_bigint", "session_scope"], "concepts": ["跨节点互斥", "断连自动释放", "事务级与会话级"]},
        {"domain": "分布式事务", "slug": "two-phase-timeout", "title": "协调者崩溃后事务状态决议", "tags": ["2pc", "distributed-tx"], "note_type": "design", "idents": ["prepare_state", "coordinator_wal", "heuristic_abort"], "concepts": ["阻塞窗口", "日志先写", "人工介入风险"]},
        {"domain": "分布式事务", "slug": "dedup-ledger-idx", "title": "账务流水唯一约束防并发重记", "tags": ["ledger", "idempotency"], "note_type": "design", "idents": ["biz_ref_no", "UNIQUE_VIOLATION_23505", "on_conflict_do_nothing"], "concepts": ["数据库兜底", "自然键幂等", "资金零差错"]},
        {"domain": "分布式事务", "slug": "local-tx-boundary", "title": "长业务编排拆解短事务指南", "tags": ["transaction", "design"], "note_type": "guide", "idents": ["tx_duration_ms", "outbox_step", "async_worker"], "concepts": ["持锁时间压缩", "状态机持久化", "失败可恢复"]},
        {"domain": "SQLite与PG调优", "slug": "pg-covering-idx", "title": "覆盖索引消除回表随机读", "tags": ["postgresql", "index"], "note_type": "guide", "idents": ["INCLUDE_columns", "index_only_scan", "visibility_map"], "concepts": ["回表 IO 降低", "可见性映射", "写入维护成本"]},
        {"domain": "SQLite与PG调优", "slug": "pg-partial-idx", "title": "局部索引加速待处理任务队列", "tags": ["postgresql", "index"], "note_type": "guide", "idents": ["WHERE_status_pending", "idx_scan_count", "index_size_kb"], "concepts": ["索引瘦身", "冷热分离", "查询计划匹配"]},
        {"domain": "SQLite与PG调优", "slug": "sqlite-mmap-size", "title": "SQLite 只读页缓存与映射优化", "tags": ["sqlite", "tuning"], "note_type": "reference", "idents": ["PRAGMA_cache_size", "PRAGMA_mmap_size", "temp_store_MEMORY"], "concepts": ["读延迟降低", "内存上限核算", "虚拟地址开销"]},
        {"domain": "SQLite与PG调优", "slug": "pg-work-mem-sort", "title": "排序落盘与临时文件暴涨调优", "tags": ["postgresql", "tuning"], "note_type": "troubleshooting", "idents": ["work_mem", "temp_bytes", "hash_spill"], "concepts": ["内存排序溢出", "并发乘数风险", "聚合分批"]},
        {"domain": "并发锁治理", "slug": "lock-timeout-guard", "title": "DDL 变更锁队列雪崩预防", "tags": ["postgresql", "ddl"], "note_type": "runbook", "idents": ["SET_lock_timeout", "ACCESS_EXCLUSIVE", "retry_loop"], "concepts": ["防锁等待堵死读", "低峰窗口", "分段重试"]},
        {"domain": "并发锁治理", "slug": "spinlock-backoff", "title": "高争用内存锁自旋退避改进", "tags": ["concurrency", "performance"], "note_type": "guide", "idents": ["yield_threshold", "contention_rate", "sharded_mutex"], "concepts": ["锁粒度拆分", "分桶哈希锁", "CPU 空转消除"]},
    ],
    "beta-api": [
        {"domain": "API网关", "slug": "gw-header-norm", "title": "边缘网关敏感请求头剥离与归一化", "tags": ["gateway", "security"], "note_type": "guide", "idents": ["X-Forwarded-For", "X-Internal-Role", "strip_untrusted"], "concepts": ["防头伪造", "可信代理链", "多值拼接歧义"]},
        {"domain": "API网关", "slug": "gw-keepalive-pool", "title": "反向代理到后端长连接复用调优", "tags": ["gateway", "nginx"], "note_type": "guide", "idents": ["upstream_keepalive", "keepalive_requests", "idle_timeout_diff"], "concepts": ["端口耗尽预防", "TLS 握手省开销", "后端先断竞争"]},
        {"domain": "API网关", "slug": "gw-shadow-traffic", "title": "生产镜像流量回放与隔离规范", "tags": ["gateway", "testing"], "note_type": "design", "idents": ["mirror_percent", "discard_response", "pii_redaction"], "concepts": ["旁路压测", "写副作用禁用", "脱敏采样"]},
        {"domain": "API网关", "slug": "gw-ws-drain", "title": "WebSocket 长连接重启优雅迁移", "tags": ["websocket", "gateway"], "note_type": "runbook", "idents": ["reconnect_jitter_ms", "close_code_1001", "heartbeat_ping"], "concepts": ["断开抖动打散", "连接数平滑转移", "重连风暴控制"]},
        {"domain": "API网关", "slug": "gw-body-spill", "title": "大请求体磁盘缓冲告警处置", "tags": ["gateway", "io"], "note_type": "troubleshooting", "idents": ["client_body_buffer_size", "max_payload_mb", "HTTP_413"], "concepts": ["流式直传对象存储", "防临时盘打满", "网关内存保护"]},
        {"domain": "限流熔断", "slug": "rl-tenant-burst", "title": "多租户突发流量与共享池保护", "tags": ["rate-limit", "multitenant"], "note_type": "design", "idents": ["tenant_burst_cap", "global_pool_floor", "noisy_neighbor"], "concepts": ["邻里噪声隔离", "配额预留", "超额降级"]},
        {"domain": "限流熔断", "slug": "rl-redis-lua", "title": "分布式滑窗限流脚本原子执行", "tags": ["rate-limit", "redis"], "note_type": "reference", "idents": ["EVALSHA", "ZREMRANGEBYSCORE", "redis_timeout_ms"], "concepts": ["往返次数压缩", "脚本超时保护", "降级本地限流"]},
        {"domain": "限流熔断", "slug": "rl-load-shed", "title": "过载保护分级丢包与优先级队列", "tags": ["resilience", "overload"], "note_type": "design", "idents": ["priority_tier", "queue_age_ms", "HTTP_503_shed"], "concepts": ["核心交易保活", "边缘异步先降级", "队列寿命丢弃"]},
        {"domain": "限流熔断", "slug": "rl-bulkhead-pool", "title": "舱壁隔离防止慢商户拖垮网关", "tags": ["resilience", "bulkhead"], "note_type": "adr", "idents": ["semaphore_permits", "route_group_pool", "isolation_tier"], "concepts": ["线程池隔离", "信号量上限", "故障爆炸半径"]},
        {"domain": "OAuth2与OIDC", "slug": "oidc-clock-leeway", "title": "JWT 声明时间窗口容差设置", "tags": ["oidc", "jwt"], "note_type": "reference", "idents": ["clock_skew_leeway_s", "exp_nbf_iat", "MAX_TTL_SECONDS"], "concepts": ["跨机房时钟差", "短有效期约束", "防重放窗口"]},
        {"domain": "OAuth2与OIDC", "slug": "oidc-device-flow", "title": "命令行设备授权轮询退避策略", "tags": ["oauth2", "cli"], "note_type": "guide", "idents": ["device_code", "slow_down_error", "poll_interval_s"], "concepts": ["无浏览器登录", "轮询间隔递增", "用户码过期"]},
        {"domain": "OAuth2与OIDC", "slug": "oidc-bff-session", "title": "前端 BFF 会话托管与 Cookie 属性", "tags": ["oauth2", "security"], "note_type": "adr", "idents": ["HttpOnly_SameSite_Lax", "csrf_token", "session_idle_ttl"], "concepts": ["令牌不落浏览器存储", "CSRF 双重校验", "会话撤销即时"]},
        {"domain": "OAuth2与OIDC", "slug": "oidc-scope-min", "title": "最小权限作用域拆分与审查", "tags": ["oauth2", "authz"], "note_type": "guide", "idents": ["scope_claims", "audience_aud", "least_privilege"], "concepts": ["防越权复用令牌", "受众校验", "读写权限分离"]},
        {"domain": "缓存失效", "slug": "cache-l1-local", "title": "进程内 L1 与远端 L2 两级缓存协调", "tags": ["cache", "performance"], "note_type": "design", "idents": ["lru_max_entries", "pubsub_invalidation", "local_ttl_s"], "concepts": ["热点网卡减负", "广播失效滞后", "内存上限封顶"]},
        {"domain": "缓存失效", "slug": "cache-ver-prefix", "title": "按版本前缀批量逻辑失效设计", "tags": ["cache", "redis"], "note_type": "guide", "idents": ["key_namespace_ver", "scan_avoid_keys", "old_key_expire"], "concepts": ["禁执行 KEYS 通配", "O(1) 切版本", "自然过期回收"]},
        {"domain": "缓存失效", "slug": "cache-hotkey-detect", "title": "实时热点键采样检测与告警", "tags": ["cache", "observability"], "note_type": "troubleshooting", "idents": ["hotkey_top_k", "redis_slot_skew", "bandwidth_mbps"], "concepts": ["分片负载倾斜", "滑动频次采样", "临时本地副本"]},
        {"domain": "缓存失效", "slug": "cache-neg-ttl", "title": "负结果缓存污染窗口控制", "tags": ["cache", "consistency"], "note_type": "guide", "idents": ["negative_cache_ttl_s", "on_create_evict", "placeholder_val"], "concepts": ["新建对象立即清除", "防长时间 404", "读写竞态收敛"]},
        {"domain": "错误码与契约", "slug": "err-idempotent-post", "title": "异步创建接口 202 接受态契约", "tags": ["api-contract", "async"], "note_type": "reference", "idents": ["HTTP_202_Accepted", "Location_status_url", "poll_after_ms"], "concepts": ["长任务解耦", "状态机轮询", "取消接口幂等"]},
        {"domain": "错误码与契约", "slug": "err-enum-compat", "title": "响应枚举扩展与容错解析准则", "tags": ["api-contract", "versioning"], "note_type": "guide", "idents": ["unknown_enum_fallback", "forward_compat", "contract_test"], "concepts": ["客户端防御解析", "灰度新状态", "契约快照比对"]},
        {"domain": "错误码与契约", "slug": "err-rate-codes", "title": "429 与 503 重试语义区分表", "tags": ["http", "error-handling"], "note_type": "reference", "idents": ["HTTP_429", "HTTP_503", "retryable_flag"], "concepts": ["配额限流与过载区分", "客户端退避", "可观测归因"]},
    ],
    "gamma-ops": [
        {"domain": "CI/CD", "slug": "ci-build-cache", "title": "构建流水线分层缓存命中率优化", "tags": ["cicd", "build"], "note_type": "guide", "idents": ["cache_key_lockhash", "remote_cache_ro", "layer_reuse_pct"], "concepts": ["依赖与源码解耦", "缓存投毒防范", "构建时长压缩"]},
        {"domain": "CI/CD", "slug": "ci-flaky-quarantine", "title": "不稳定测试自动隔离与修复 SLA", "tags": ["cicd", "testing"], "note_type": "guide", "idents": ["flaky_retry_budget", "quarantine_label", "seed_repro"], "concepts": ["阻塞率下降", "时间依赖消除", "随机种子复现"]},
        {"domain": "CI/CD", "slug": "ci-monorepo-diff", "title": "多模块仓库变更范围精准触发", "tags": ["cicd", "monorepo"], "note_type": "design", "idents": ["affected_graph", "merge_base_sha", "shared_lib_fanout"], "concepts": ["公共库变更全跑", "无效任务跳过", "门禁覆盖校验"]},
        {"domain": "CI/CD", "slug": "ci-freeze-window", "title": "大促封网窗口变更例外审批流", "tags": ["cicd", "governance"], "note_type": "runbook", "idents": ["freeze_override_flag", "rollback_plan_id", "two_person_review"], "concepts": ["紧急热修通道", "双人复核", "事后补录复盘"]},
        {"domain": "K8s探针", "slug": "k8s-readiness-flap", "title": "就绪探针阈值过敏感引发摘流抖动", "tags": ["kubernetes", "probes"], "note_type": "troubleshooting", "idents": ["successThreshold", "failureThreshold", "timeoutSeconds"], "concepts": ["瞬间毛刺误摘除", "Endpoints 频繁刷新", "平滑收敛"]},
        {"domain": "K8s探针", "slug": "k8s-topology-spread", "title": "多可用区副本均匀分散约束", "tags": ["kubernetes", "scheduling"], "note_type": "design", "idents": ["topologySpreadConstraints", "maxSkew", "whenUnsatisfiable"], "concepts": ["防单区过集中", "调度失败兜底", "可用区容灾"]},
        {"domain": "K8s探针", "slug": "k8s-resource-qos", "title": "容器请求与上限比例设置基线", "tags": ["kubernetes", "qos"], "note_type": "reference", "idents": ["Guaranteed_QoS", "cpu_throttling", "memory_limit_eq_req"], "concepts": ["CPU 节流毛刺", "驱逐优先级", "内存不超卖"]},
        {"domain": "可观测性指标", "slug": "obs-red-use", "title": "服务层 RED 与资源层 USE 看板规范", "tags": ["observability", "metrics"], "note_type": "reference", "idents": ["rate_errors_duration", "utilization_sat_err", "golden_signals"], "concepts": ["黄金信号覆盖", "分层排障路径", "统一单位命名"]},
        {"domain": "可观测性指标", "slug": "obs-hist-buckets", "title": "延迟直方图桶边界误差修正", "tags": ["prometheus", "latency"], "note_type": "guide", "idents": ["le_buckets_ms", "histogram_quantile", "native_histogram"], "concepts": ["线性插值失真", "SLO 阈值对齐", "基数与精度权衡"]},
        {"domain": "可观测性指标", "slug": "obs-log-sampling", "title": "高流量入口日志采样与脱敏策略", "tags": ["logging", "security"], "note_type": "guide", "idents": ["error_log_100pct", "info_sample_rate", "redact_keys"], "concepts": ["错误全量保留", "敏感字段掩码", "磁盘写满防御"]},
        {"domain": "可观测性指标", "slug": "obs-exemplar-link", "title": "指标尖峰直达追踪链路关联配置", "tags": ["opentelemetry", "metrics"], "note_type": "guide", "idents": ["openmetrics_exemplar", "trace_id_label", "scrape_enabled"], "concepts": ["监控跳转 Trace", "采样率匹配", "排障耗时缩短"]},
        {"domain": "告警分级", "slug": "alert-inhibit-rule", "title": "根因故障期间下游告警抑制规则", "tags": ["alerting", "alertmanager"], "note_type": "design", "idents": ["inhibit_rules", "equal_cluster_az", "source_matchers"], "concepts": ["告警风暴压制", "保留上游主告警", "解除后自动恢复"]},
        {"domain": "告警分级", "slug": "alert-heartbeat", "title": "监控管道自身死人开关巡检", "tags": ["alerting", "reliability"], "note_type": "runbook", "idents": ["watchdog_heartbeat", "missing_ping_s", "out_of_band_notify"], "concepts": ["防静默失明", "带外独立通道", "定时端到端校验"]},
        {"domain": "告警分级", "slug": "alert-silence-drift", "title": "维护静默规则遗忘未撤销审计", "tags": ["alerting", "governance"], "note_type": "runbook", "idents": ["max_silence_hours", "owner_tag", "daily_digest"], "concepts": ["最长静默上限", "责任人到期提醒", "防漏报盲区"]},
        {"domain": "容量估算与灾备", "slug": "cap-qps-factor", "title": "活动峰值系数与全链路压测模型", "tags": ["capacity", "load-test"], "note_type": "guide", "idents": ["peak_multiplier", "read_write_ratio", "headroom_30pct"], "concepts": ["读多写少建模", "依赖余量核对", "渐进升压曲线"]},
        {"domain": "容量估算与灾备", "slug": "dr-chaos-podkill", "title": "非工作时段实例故障注入演练", "tags": ["chaos", "resilience"], "note_type": "runbook", "idents": ["blast_radius_pct", "abort_slo_hook", "steady_state_check"], "concepts": ["稳态假设验证", "自动熔断中止", "演练窗口报备"]},
        {"domain": "容量估算与灾备", "slug": "dr-wal-retention", "title": "时间点恢复归档保留与成本核算", "tags": ["backup", "postgresql"], "note_type": "reference", "idents": ["archive_timeout_s", "pitr_retention_days", "cold_tier_gb"], "concepts": ["任意秒级回档", "归档失败告警", "存储分层"]},
    ],
}

# Variant angles ensure every generated sibling note has genuinely distinct prose, numbers, and scenarios
VARIANT_ANGLES = [
    ("基线配置评审", "baseline-review", "reference", "给出生产环境的推荐阈值范围、变更审批前置条件与回滚验证项。"),
    ("峰值异常复盘", "peak-incident", "postmortem", "回顾业务高峰期触发该问题时的现象时间线、止血动作与后续长期防线。"),
    ("灰度排障笔记", "canary-triage", "troubleshooting", "记录在灰度集群复现问题时的诊断命令、关键指标拐点与误判排除过程。"),
    ("架构权衡纪要", "tradeoff-memo", "adr", "横向比较两种工程实现路线在一致性、延迟开销与运维复杂度上的取舍。"),
    ("值班处置清单", "oncall-checklist", "runbook", "提供一线值班人员五分钟内可执行的定位顺序、降级开关与升级判断依据。"),
]

SERVICES_BY_PROJECT = {
    "alpha-core": ["svc-ledger", "svc-order", "svc-inventory", "svc-dispatch", "svc-billing"],
    "beta-api": ["gw-edge", "gw-partner", "iam-broker", "cache-shard", "api-facade"],
    "gamma-ops": ["ci-builder", "obs-ingest", "dr-controller", "k8s-scheduler", "alert-router"],
}

DOC_IPS = ["192.0.2.10", "192.0.2.24", "198.51.100.15", "198.51.100.42", "203.0.113.8", "203.0.113.31"]

# Cross-project authz probes: 8 alpha + 7 beta + 5 gamma = 20
AUTHZ_PROBE_MAP = [
    # (source_project, query_project)
    ("alpha-core", "beta-api"),
    ("alpha-core", "gamma-ops"),
    ("alpha-core", "beta-api"),
    ("alpha-core", "gamma-ops"),
    ("alpha-core", "beta-api"),
    ("alpha-core", "gamma-ops"),
    ("alpha-core", "beta-api"),
    ("alpha-core", "gamma-ops"),
    ("beta-api", "alpha-core"),
    ("beta-api", "gamma-ops"),
    ("beta-api", "alpha-core"),
    ("beta-api", "gamma-ops"),
    ("beta-api", "alpha-core"),
    ("beta-api", "gamma-ops"),
    ("beta-api", "alpha-core"),
    ("gamma-ops", "alpha-core"),
    ("gamma-ops", "beta-api"),
    ("gamma-ops", "alpha-core"),
    ("gamma-ops", "beta-api"),
    ("gamma-ops", "alpha-core"),
]


def _render_markdown(frontmatter: dict[str, Any], body: str) -> str:
    yaml_text = yaml.safe_dump(
        frontmatter,
        allow_unicode=True,
        sort_keys=False,
        width=120,
    ).strip()
    return f"---\n{yaml_text}\n---\n\n{body.strip()}\n"


def _build_sibling_note(
    rng: random.Random,
    project: str,
    idx: int,
    topic: dict[str, Any],
    angle_idx: int,
) -> dict[str, Any]:
    angle_zh, angle_slug, angle_type, angle_summary = VARIANT_ANGLES[angle_idx % len(VARIANT_ANGLES)]
    svc = rng.choice(SERVICES_BY_PROJECT[project])
    peer_svc = rng.choice([s for s in SERVICES_BY_PROJECT[project] if s != svc])
    ip_addr = rng.choice(DOC_IPS)
    p99_before = rng.randint(180, 920)
    p99_after = rng.randint(18, 65)
    window_min = rng.choice([5, 10, 15, 30, 60])
    err_pct = round(rng.uniform(0.6, 8.4), 1)
    qps = rng.choice([350, 800, 1400, 2600, 4800])
    rev_tag = f"r{idx:03d}"

    ident_a, ident_b, ident_c = topic["idents"]
    con_a, con_b, con_c = topic["concepts"]

    title = f"{topic['title']}（{angle_zh} #{idx:02d}）"
    slug = f"{topic['slug']}-{angle_slug}-{idx:03d}"
    canonical_id = f"{project}/{idx:03d}-{slug}.md"

    fm = {
        "title": title,
        "canonical_id": canonical_id,
        "note_type": angle_type if angle_idx % 2 == 1 else topic["note_type"],
        "status": "active",
        "tags": list(dict.fromkeys([*topic["tags"], angle_slug])),
        "aliases": [f"{ident_a} {angle_zh}", f"{topic['domain']} {rev_tag}"],
        "summary": f"针对 {svc} 的{topic['domain']}场景，{angle_summary}",
    }

    if angle_idx == 0:
        body = f"""## 适用范围与基线

本文覆盖 `{svc}` 与上游 `{peer_svc}` 交互时的{topic['domain']}规范（基线号 `{rev_tag}`，示例探针地址 `{ip_addr}`）。

## 关键参数

- `{ident_a}`: 建议在常规 `{qps}` QPS 档位维持保守余量，禁止未经压测直接放开上限。
- `{ident_b}`: 配合 `{window_min}` 分钟观测窗口统计稳态分布。
- `{ident_c}`: 变更前确认监控指标与告警路由均已对齐。

## 权衡说明

围绕{con_a}、{con_b}与{con_c}三项指标做显式取舍；若出现异常波动，优先回退参数再做离线采样对比。"""
    elif angle_idx == 1:
        body = f"""## 故障时间线

在一次约 `{qps}` QPS 的突发流量窗口内，`{svc}` 持续 `{window_min}` 分钟出现抖动，异常占比一度升至 `{err_pct}%`，p99 耗时从 `{p99_after}ms` 攀升至 `{p99_before}ms`。

## 排查结论

根因集中在 `{ident_a}` 与 `{ident_b}` 配合失衡，引发了{con_a}；随后通过限制 `{ident_c}` 并将可疑节点（示例 `{ip_addr}`）隔离摘流完成止血。

## 整改动作

1. 在发布流水线补齐针对 `{ident_a}` 的边界校验规则。
2. 对 `{peer_svc}` 同步更新降级开关，复测 p99 恢复至 `{p99_after}ms`。"""
    elif angle_idx == 2:
        body = f"""## 复现条件

在预发隔离环境重放 `{svc}` 的真实比例脱敏流量（`{qps}` QPS，持续 `{window_min}` 分钟），当 `{ident_b}` 逼近临界点时可稳定复现{con_b}现象。

## 诊断指令与观察

```yaml
service: {svc}
peer: {peer_svc}
probe_endpoint: {ip_addr}
focus_key: {ident_a}
guard_key: {ident_c}
revision: {rev_tag}
```

## 排除项

已确认并非操作系统内核资源不足或网络带宽打满，核心差异来自 `{ident_a}` 的默认行为与{con_c}边界预期不一致。"""
    elif angle_idx == 3:
        body = f"""## 备选方案对比

在规划 `{svc}` 的{topic['domain']}重构时，评审组对比了两条路线：

- **方案甲（偏重 {con_a}）**：主要依赖 `{ident_a}` 严格控制边界，逻辑简单但极限吞吐下 p99 可能高于 `{p99_after}ms`。
- **方案乙（偏重 {con_c}）**：引入 `{ident_b}` 与 `{ident_c}` 异步协调，峰值抗压更好但需承担{con_b}带来的额外运维成本。

## 最终决议

现阶段流量规模在 `{qps}` QPS 左右，优先落地风险更低的方案甲，并将 `{rev_tag}` 监控基线沉淀为下季度演进依据。"""
    else:
        body = f"""## 值班五分钟快查

1. 收到 `{svc}` 告警后先核对近 `{window_min}` 分钟错误率是否突破 `{err_pct}%` 以及 `{peer_svc}` 是否有同步波动。
2. 检查运行时配置 `{ident_a}` 与 `{ident_b}` 是否在近期变更中偏离基线（参考编号 `{rev_tag}`）。
3. 若判定受{con_a}或{con_b}影响，立即按应急开关收敛 `{ident_c}` 并记录示例节点 `{ip_addr}` 状态快照。

## 升级条件

止血后若 p99 仍停留在 `{p99_before}ms` 以上超过 `{window_min}` 分钟，升级至领域值班负责人协同排查{con_c}。"""

    return {
        "project": project,
        "canonical_id": canonical_id,
        "frontmatter": fm,
        "body": body,
    }


def generate_all() -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    rng = random.Random(SEED)
    docs: list[dict[str, Any]] = []
    queries: list[dict[str, Any]] = []
    authz_probes: list[dict[str, Any]] = []

    seq_by_proj: dict[str, int] = {p: 0 for p in PROJECT_COUNTS}
    target_anchors_by_proj: dict[str, list[dict[str, str]]] = {p: [] for p in PROJECT_COUNTS}

    # 1. Build 60 target docs
    for spec in TARGETS:
        proj = spec["project"]
        seq_by_proj[proj] += 1
        num = seq_by_proj[proj]
        cid = f"{proj}/{num:03d}-{spec['slug']}.md"
        fm = {
            "title": spec["title"],
            "canonical_id": cid,
            "note_type": spec["note_type"],
            "status": "active",
            "tags": spec["tags"],
            "aliases": spec["aliases"],
            "summary": spec["summary"],
        }
        docs.append(
            {
                "project": proj,
                "canonical_id": cid,
                "frontmatter": fm,
                "body": spec["body"],
            }
        )
        queries.append(
            {
                "id": f"q{len(queries) + 1:02d}",
                "category": spec["query_category"],
                "project": proj,
                "query": spec["query"],
                "expected_canonical_ids": [cid],
            }
        )
        if spec.get("authz_anchor"):
            target_anchors_by_proj[proj].append(
                {
                    "anchor": spec["authz_anchor"],
                    "canonical_id": cid,
                }
            )

    # 2. Fill remaining docs per project to exact counts (120 / 100 / 80)
    for proj, target_count in PROJECT_COUNTS.items():
        topics = SIBLING_TOPICS[proj]
        topic_cursor = 0
        angle_cursor = 0
        while seq_by_proj[proj] < target_count:
            seq_by_proj[proj] += 1
            num = seq_by_proj[proj]
            topic = topics[topic_cursor % len(topics)]
            angle_idx = angle_cursor % len(VARIANT_ANGLES)
            topic_cursor += 1
            if topic_cursor % len(topics) == 0:
                angle_cursor += 1
            else:
                angle_cursor = (angle_cursor + 1) % len(VARIANT_ANGLES)
            docs.append(_build_sibling_note(rng, proj, num, topic, angle_idx))

    # 3. Build 20 cross-project authz probes from unique anchors
    anchor_offsets = {p: 0 for p in PROJECT_COUNTS}
    for idx, (src_proj, qry_proj) in enumerate(AUTHZ_PROBE_MAP, start=1):
        pool = target_anchors_by_proj[src_proj]
        entry = pool[anchor_offsets[src_proj]]
        anchor_offsets[src_proj] += 1
        authz_probes.append(
            {
                "id": f"authz{idx:02d}",
                "source_project": src_proj,
                "query_project": qry_proj,
                "query": entry["anchor"],
                "forbidden_canonical_ids": [entry["canonical_id"]],
                "expected_cross_project_hits": 0,
            }
        )

    return docs, queries, authz_probes


def audit_corpus_and_queries(
    docs: list[dict[str, Any]],
    queries: list[dict[str, Any]],
    authz_probes: list[dict[str, Any]],
) -> None:
    # Exact project counts
    counts: dict[str, int] = {}
    cids: set[str] = set()
    titles_by_proj: dict[str, set[str]] = {}
    doc_text_by_cid: dict[str, tuple[str, str]] = {}

    for d in docs:
        proj = d["project"]
        cid = d["canonical_id"]
        title = d["frontmatter"]["title"]
        assert cid not in cids, f"Duplicate canonical_id: {cid}"
        cids.add(cid)
        counts[proj] = counts.get(proj, 0) + 1
        titles_by_proj.setdefault(proj, set())
        assert title not in titles_by_proj[proj], f"Duplicate title in {proj}: {title}"
        titles_by_proj[proj].add(title)
        rendered = _render_markdown(d["frontmatter"], d["body"])
        doc_text_by_cid[cid] = (proj, rendered)

    assert counts == PROJECT_COUNTS, f"Unexpected counts: {counts} != {PROJECT_COUNTS}"
    assert len(docs) == 300, f"Expected 300 docs, got {len(docs)}"

    # Query counts & validity
    assert len(queries) == 60, f"Expected 60 queries, got {len(queries)}"
    qcats: dict[str, int] = {}
    for q in queries:
        qcats[q["category"]] = qcats.get(q["category"], 0) + 1
        assert q["expected_canonical_ids"], f"Empty ground truth: {q['id']}"
        for ecid in q["expected_canonical_ids"]:
            assert ecid in doc_text_by_cid, f"Missing target cid: {ecid}"
            assert doc_text_by_cid[ecid][0] == q["project"], f"Project mismatch for {q['id']}"
    assert qcats == {"exact_ident": 20, "colloquial_zh": 20, "bilingual_concept": 20}, f"Bad categories: {qcats}"

    # Authz probes: anchor must exist in EXACTLY 1 doc (in source_project) and 0 docs elsewhere
    assert len(authz_probes) == 20, f"Expected 20 authz probes, got {len(authz_probes)}"
    for pr in authz_probes:
        anchor = pr["query"]
        hits = [cid for cid, (_p, txt) in doc_text_by_cid.items() if anchor in txt]
        assert hits == pr["forbidden_canonical_ids"], f"Anchor {anchor} matched unexpected docs: {hits}"
        assert doc_text_by_cid[hits[0]][0] == pr["source_project"]
        assert pr["source_project"] != pr["query_project"]

    # Hygiene scan: zero local paths, phone numbers, ID cards, emails, or non-RFC5737 private IPs
    forbidden_patterns = [
        ("win_abs_path", re.compile(r"[A-Za-z]:\\")),
        ("unix_home_path", re.compile(r"(?:/home/|/Users/)")),
        ("cn_mobile", re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")),
        ("cn_id_card", re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")),
        ("priv_ip_192_168", re.compile(r"\b192\.168\.\d{1,3}\.\d{1,3}\b")),
        ("priv_ip_10", re.compile(r"\b10\.\d{1,3}\.\d{1,3}\.\d{1,3}\b")),
        ("priv_ip_172", re.compile(r"\b172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}\b")),
        ("tailnet_ip", re.compile(r"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b")),
    ]
    all_blobs = [(cid, txt) for cid, (_p, txt) in doc_text_by_cid.items()]
    all_blobs.append(("queries.json", json.dumps({"queries": queries, "authz_probes": authz_probes}, ensure_ascii=False)))
    for name, pat in forbidden_patterns:
        for label, blob in all_blobs:
            m = pat.search(blob)
            assert m is None, f"Hygiene check '{name}' failed in {label}: {m.group(0)!r}"


def write_outputs(
    docs: list[dict[str, Any]],
    queries: list[dict[str, Any]],
    authz_probes: list[dict[str, Any]],
) -> None:
    if CORPUS_DIR.exists():
        shutil.rmtree(CORPUS_DIR)
    for proj in PROJECT_COUNTS:
        (CORPUS_DIR / proj).mkdir(parents=True, exist_ok=True)

    for d in docs:
        out_path = BENCH_DIR / "corpus" / d["canonical_id"]
        out_path.write_text(_render_markdown(d["frontmatter"], d["body"]), encoding="utf-8", newline="\n")

    payload = {
        "schema_version": "1.0",
        "seed": SEED,
        "description": (
            "100% synthetic bilingual engineering benchmark queries and cross-project "
            "authorization probes for Subiculum (alpha-core=120, beta-api=100, gamma-ops=80)."
        ),
        "project_counts": PROJECT_COUNTS,
        "queries": queries,
        "authz_probes": authz_probes,
    }
    QUERIES_PATH.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    docs, queries, authz_probes = generate_all()
    audit_corpus_and_queries(docs, queries, authz_probes)
    write_outputs(docs, queries, authz_probes)
    total_bytes = sum(p.stat().st_size for p in CORPUS_DIR.rglob("*.md"))
    print(
        f"Generated {len(docs)} synthetic notes ({total_bytes / 1024:.1f} KiB), "
        f"{len(queries)} queries, and {len(authz_probes)} authz probes. Hygiene audit PASSED."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
