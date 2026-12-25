---
title: 两阶段提交预备事务容量配置指南
canonical_id: alpha-core/002-pg-prepared-xacts.md
note_type: reference
status: active
tags:
- postgresql
- 2pc
- distributed-tx
aliases:
- prepared transactions
- XA 事务容量
summary: 说明数据库服务端允许并发挂起预备事务的参数基线与残留清理流程。
---

## 典型报错

协调者 `svc-coordinator` 向 PostgreSQL 发送 `PREPARE TRANSACTION` 时抛出 `prepared transactions are disabled`，检查 `SHOW max_prepared_transactions;` 显示为 `0`。

## 配置基线

- 在 `postgresql.conf` 中设置 `max_prepared_transactions = 64`（不得高于 `max_connections` 的一半），修改后需要重启实例生效。
- 预备事务会阻止 VACUUM 清理早期行版本，必须配套监控视图 `pg_prepared_xacts` 中 `now() - prepared > interval '5 minutes'` 的孤儿记录。

## 孤儿恢复流程

先在协调者审计表中确认该 `gid` 最终决议为提交或回滚，再执行 `ROLLBACK PREPARED '<gid>';` 或 `COMMIT PREPARED '<gid>';`。演练编号 `ANCHOR_ALPHA_2PCMAX_M3R`。
