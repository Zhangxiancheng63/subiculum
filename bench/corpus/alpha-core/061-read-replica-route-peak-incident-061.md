---
title: '多从库读写路由与延迟剔除（峰值异常复盘 #61）'
canonical_id: alpha-core/061-read-replica-route-peak-incident-061.md
note_type: postmortem
status: active
tags:
- postgresql
- replica
- peak-incident
aliases:
- max_replay_lag_ms 峰值异常复盘
- 架构 ADR r061
summary: 针对 svc-order 的架构 ADR场景，回顾业务高峰期触发该问题时的现象时间线、止血动作与后续长期防线。
---

## 故障时间线

在一次约 `800` QPS 的突发流量窗口内，`svc-order` 持续 `10` 分钟出现抖动，异常占比一度升至 `6.7%`，p99 耗时从 `46ms` 攀升至 `210ms`。

## 排查结论

根因集中在 `max_replay_lag_ms` 与 `pg_last_xact_replay_timestamp` 配合失衡，引发了副本延迟摘除；随后通过限制 `read_after_write` 并将可疑节点（示例 `203.0.113.31`）隔离摘流完成止血。

## 整改动作

1. 在发布流水线补齐针对 `max_replay_lag_ms` 的边界校验规则。
2. 对 `svc-dispatch` 同步更新降级开关，复测 p99 恢复至 `46ms`。
