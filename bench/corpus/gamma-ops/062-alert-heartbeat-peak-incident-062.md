---
title: '监控管道自身死人开关巡检（峰值异常复盘 #62）'
canonical_id: gamma-ops/062-alert-heartbeat-peak-incident-062.md
note_type: postmortem
status: active
tags:
- alerting
- reliability
- peak-incident
aliases:
- watchdog_heartbeat 峰值异常复盘
- 告警分级 r062
summary: 针对 obs-ingest 的告警分级场景，回顾业务高峰期触发该问题时的现象时间线、止血动作与后续长期防线。
---

## 故障时间线

在一次约 `350` QPS 的突发流量窗口内，`obs-ingest` 持续 `30` 分钟出现抖动，异常占比一度升至 `2.4%`，p99 耗时从 `59ms` 攀升至 `874ms`。

## 排查结论

根因集中在 `watchdog_heartbeat` 与 `missing_ping_s` 配合失衡，引发了防静默失明；随后通过限制 `out_of_band_notify` 并将可疑节点（示例 `203.0.113.31`）隔离摘流完成止血。

## 整改动作

1. 在发布流水线补齐针对 `watchdog_heartbeat` 的边界校验规则。
2. 对 `alert-router` 同步更新降级开关，复测 p99 恢复至 `59ms`。
