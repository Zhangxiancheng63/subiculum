---
title: PostgreSQL 行锁环路死锁治理规范
canonical_id: alpha-core/009-deadlock-ab-order.md
note_type: troubleshooting
status: active
tags:
- postgresql
- deadlock
- ordering
aliases:
- 死锁环路
- AB-BA locking
summary: 规范多行资金划转场景下的统一加锁顺序，消除循环等待检测回滚。
---

## 常见诱因

批量调账或双账户划转请求 A 先锁定行 `acct_101` 再请求 `acct_202`，并发请求 B 却按相反顺序执行，数据库检测器在 `deadlock_timeout`（默认 1 秒）后中止其中一方并抛出 `40P01`。

## 工程约束

- 在进入事务前对所有目标主键执行 `sorted(set(account_ids))` 升序排列，使用 `SELECT ... FOR UPDATE ORDER BY account_id` 一次性获取全部互斥锁。
- 对跨表聚合更新固定父表优先、子表其次的全局拓扑顺序。
- 避免将无关索引列包含在热路径 `UPDATE` 中，减少额外索引行争用。

## 复核方式

开启 `log_lock_waits = on`，在压测环境下确认 `pg_stat_database.deadlocks` 增量保持为 0。
