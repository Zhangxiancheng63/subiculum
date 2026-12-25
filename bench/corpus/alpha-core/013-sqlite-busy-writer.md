---
title: SQLite WAL 单写者排队与短事务约束
canonical_id: alpha-core/013-sqlite-busy-writer.md
note_type: guide
status: active
tags:
- sqlite
- concurrency
- wal
aliases:
- SQLITE_BUSY
- 单写者队列
summary: 降低多协程竞争 SQLite 写锁时立即返回忙碌错误的概率。
---

## 机制原因

SQLite 即使启用 `journal_mode=WAL` 实现读写并发，同一时刻仍只允许一个写事务推进提交。如果写事务期间穿插网络等待或未设等待宽限，并发写入者会立刻撞上 `SQLITE_BUSY`。

## 优化三板斧

1. 全部连接初始化时设置 `PRAGMA busy_timeout = 5000;` 并开启 `BEGIN IMMEDIATE` 避免读锁升级死锁。
2. 将所有外部 RPC、模型推理和文件压缩移至事务外，事务内只保留毫秒级纯 SQL 读写。
3. 多线程/多协程写入场景收敛到单一异步写队列 Actor 串行化提交，可顺带合并微小写入批次降低 `fsync` 频率。
