---
title: 空闲事务会话超时断连处置指南
canonical_id: alpha-core/005-pg-idle-in-tx-timeout.md
note_type: troubleshooting
status: active
tags:
- postgresql
- connection-pool
- timeout
aliases:
- idle in transaction
- SQLSTATE 25P03
summary: 治理应用拿到连接开启事务后长时间未提交引发的快照滞留与断开。
---

## 告警特征

`svc-billing` 日志批量出现 `FATAL: terminating connection due to idle-in-transaction timeout`，客户端报错 `25P03`，伴随数据库 `pg_stat_activity` 中出现大量 `state = 'idle in transaction'`。

## 配置与代码边界

- 生产默认将 `idle_in_transaction_session_timeout` 设为 `15s`（批处理专用账号放宽到 `60s`）。
- 连接池必须开启 `test_on_borrow` 或健康探活，防止把服务端已终止的半开连接继续分发给业务协程。

## 根治手段

排查 ORM 隐式开启的读事务与异步生成器提前 `return` 路径，统一通过上下文管理器保证 `commit` 或 `rollback`。关联标记 `ANCHOR_ALPHA_IDLETX_W2D`。
