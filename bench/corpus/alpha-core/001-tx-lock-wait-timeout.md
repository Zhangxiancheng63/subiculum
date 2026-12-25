---
title: 订单库行级互斥等待超时排障手册
canonical_id: alpha-core/001-tx-lock-wait-timeout.md
note_type: troubleshooting
status: active
tags:
- postgresql
- locking
- transaction
aliases:
- row lock timeout
- pg_locks 排障
summary: 定位并处置高并发事务争用同一账户行引发的等待超限异常。
---

## 现象与日志特征

当 `svc-ledger` 在峰值窗口并发更新同一余额汇总行时，应用层会返回错误码 `ERR_TX_LOCK_WAIT_4091`（对应底层 SQLSTATE `55P03`），并伴随 p99 写入耗时骤升。

## 排查步骤

1. 在只读排障会话执行 `SELECT pid, wait_event_type, wait_event, query FROM pg_stat_activity WHERE wait_event = 'Lock';` 识别阻塞链头部会话。
2. 结合 `pg_locks` 关联 `granted = false` 与 `granted = true` 的记录，确认持锁事务是否夹杂远程 RPC 调用。
3. 核查连接参数 `lock_timeout = '1500ms'` 与 `statement_timeout = '5000ms'`，防止请求无上限堆积占满连接池。

## 处置与验证

将外部通知与风控校验移出数据库事务边界，按主键字典序批量加锁，并在应用层对 `ERR_TX_LOCK_WAIT_4091` 启用带抖动（jitter）的有限重试。压测基线标记 `ANCHOR_ALPHA_TX4091_Z7Q`。
