---
title: '虚拟机时钟回拨导致分布式 ID 冲突（峰值异常复盘 #31）'
canonical_id: alpha-core/031-clock-jump-ntp-peak-incident-031.md
note_type: postmortem
status: active
tags:
- time
- snowflake
- peak-incident
aliases:
- CLOCK_MONOTONIC 峰值异常复盘
- 微服务排障 r031
summary: 针对 svc-ledger 的微服务排障场景，回顾业务高峰期触发该问题时的现象时间线、止血动作与后续长期防线。
---

## 故障时间线

在一次约 `4800` QPS 的突发流量窗口内，`svc-ledger` 持续 `30` 分钟出现抖动，异常占比一度升至 `3.7%`，p99 耗时从 `26ms` 攀升至 `801ms`。

## 排查结论

根因集中在 `CLOCK_MONOTONIC` 与 `NTP_slewing` 配合失衡，引发了雪花序列回退；随后通过限制 `max_drift_ms` 并将可疑节点（示例 `203.0.113.8`）隔离摘流完成止血。

## 整改动作

1. 在发布流水线补齐针对 `CLOCK_MONOTONIC` 的边界校验规则。
2. 对 `svc-order` 同步更新降级开关，复测 p99 恢复至 `26ms`。
