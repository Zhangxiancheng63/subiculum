---
title: '时间点恢复归档保留与成本核算（峰值异常复盘 #32）'
canonical_id: gamma-ops/032-dr-wal-retention-peak-incident-032.md
note_type: postmortem
status: active
tags:
- backup
- postgresql
- peak-incident
aliases:
- archive_timeout_s 峰值异常复盘
- 容量估算与灾备 r032
summary: 针对 k8s-scheduler 的容量估算与灾备场景，回顾业务高峰期触发该问题时的现象时间线、止血动作与后续长期防线。
---

## 故障时间线

在一次约 `2600` QPS 的突发流量窗口内，`k8s-scheduler` 持续 `15` 分钟出现抖动，异常占比一度升至 `6.7%`，p99 耗时从 `59ms` 攀升至 `636ms`。

## 排查结论

根因集中在 `archive_timeout_s` 与 `pitr_retention_days` 配合失衡，引发了任意秒级回档；随后通过限制 `cold_tier_gb` 并将可疑节点（示例 `203.0.113.31`）隔离摘流完成止血。

## 整改动作

1. 在发布流水线补齐针对 `archive_timeout_s` 的边界校验规则。
2. 对 `dr-controller` 同步更新降级开关，复测 p99 恢复至 `59ms`。
