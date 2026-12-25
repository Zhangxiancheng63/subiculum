---
title: '事件溯源聚合根快照压缩策略（峰值异常复盘 #81）'
canonical_id: alpha-core/081-event-sourcing-snap-peak-incident-081.md
note_type: postmortem
status: active
tags:
- event-sourcing
- adr
- peak-incident
aliases:
- snapshot_interval_events 峰值异常复盘
- 架构 ADR r081
summary: 针对 svc-inventory 的架构 ADR场景，回顾业务高峰期触发该问题时的现象时间线、止血动作与后续长期防线。
---

## 故障时间线

在一次约 `350` QPS 的突发流量窗口内，`svc-inventory` 持续 `5` 分钟出现抖动，异常占比一度升至 `7.5%`，p99 耗时从 `32ms` 攀升至 `847ms`。

## 排查结论

根因集中在 `snapshot_interval_events` 与 `aggregate_version` 配合失衡，引发了重放开销控制；随后通过限制 `replay_ms` 并将可疑节点（示例 `203.0.113.8`）隔离摘流完成止血。

## 整改动作

1. 在发布流水线补齐针对 `snapshot_interval_events` 的边界校验规则。
2. 对 `svc-order` 同步更新降级开关，复测 p99 恢复至 `32ms`。
