---
title: '局部索引加速待处理任务队列（峰值异常复盘 #116）'
canonical_id: alpha-core/116-pg-partial-idx-peak-incident-116.md
note_type: postmortem
status: active
tags:
- postgresql
- index
- peak-incident
aliases:
- WHERE_status_pending 峰值异常复盘
- SQLite与PG调优 r116
summary: 针对 svc-ledger 的SQLite与PG调优场景，回顾业务高峰期触发该问题时的现象时间线、止血动作与后续长期防线。
---

## 故障时间线

在一次约 `350` QPS 的突发流量窗口内，`svc-ledger` 持续 `60` 分钟出现抖动，异常占比一度升至 `3.6%`，p99 耗时从 `31ms` 攀升至 `292ms`。

## 排查结论

根因集中在 `WHERE_status_pending` 与 `idx_scan_count` 配合失衡，引发了索引瘦身；随后通过限制 `index_size_kb` 并将可疑节点（示例 `192.0.2.10`）隔离摘流完成止血。

## 整改动作

1. 在发布流水线补齐针对 `WHERE_status_pending` 的边界校验规则。
2. 对 `svc-inventory` 同步更新降级开关，复测 p99 恢复至 `31ms`。
