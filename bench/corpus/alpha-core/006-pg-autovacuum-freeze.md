---
title: 事务 ID 回卷阈值预防与应急清理
canonical_id: alpha-core/006-pg-autovacuum-freeze.md
note_type: runbook
status: active
tags:
- postgresql
- autovacuum
- maintenance
aliases:
- txid wraparound
- vacuum freeze
summary: 监测表级 age(relfrozenxid) 逼近上限时的防回卷冻结流程。
---

## 风险等级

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

优先确认是否有失效复制槽（`pg_replication_slots`）或长事务卡住 xmin horizon；解除阻塞后临时上调 `autovacuum_vacuum_cost_limit = 2000` 并针对热点大表分批运行 `VACUUM (FREEZE, VERBOSE) target_table;`。锚点 `ANCHOR_ALPHA_FREEZE_T9B`。
