---
title: 嵌入式数据库日志检查点阈值调优
canonical_id: alpha-core/004-sqlite-wal-autocheckpoint.md
note_type: guide
status: active
tags:
- sqlite
- wal
- storage
aliases:
- SQLite checkpoint
- WAL 膨胀控制
summary: 控制预写日志自动回写页数与长读事务阻塞引发的磁盘增长。
---

## 问题背景

`svc-edge-cache` 将 `PRAGMA wal_autocheckpoint=2000;` 改为 `50000` 以追求写入吞吐，叠加只读快照连接未及时关闭，导致 `-wal` 侧车文件在数小时内涨至数 GB。

## 检查点机制要点

- `wal_autocheckpoint=2000`（默认 4KB 页下约 8MB）能在写吞吐与恢复时长之间取得平衡。
- 若存在长时间未提交的读快照，即使触发 `PASSIVE` 检查点也无法复用尾部帧，需要定期执行 `PRAGMA wal_checkpoint(TRUNCATE);` 并限制单次读事务存活时间。

## 观测指标

采集 `-wal` 文件字节数与 `busy/log/checkpointed` 三元组，连续三次 `busy=1` 时发出磁盘告警。样本键 `ANCHOR_ALPHA_SQLWAL_P4N`。
