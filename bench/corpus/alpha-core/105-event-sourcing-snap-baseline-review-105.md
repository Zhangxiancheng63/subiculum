---
title: '事件溯源聚合根快照压缩策略（基线配置评审 #105）'
canonical_id: alpha-core/105-event-sourcing-snap-baseline-review-105.md
note_type: adr
status: active
tags:
- event-sourcing
- adr
- baseline-review
aliases:
- snapshot_interval_events 基线配置评审
- 架构 ADR r105
summary: 针对 svc-inventory 的架构 ADR场景，给出生产环境的推荐阈值范围、变更审批前置条件与回滚验证项。
---

## 适用范围与基线

本文覆盖 `svc-inventory` 与上游 `svc-ledger` 交互时的架构 ADR规范（基线号 `r105`，示例探针地址 `203.0.113.8`）。

## 关键参数

- `snapshot_interval_events`: 建议在常规 `2600` QPS 档位维持保守余量，禁止未经压测直接放开上限。
- `aggregate_version`: 配合 `60` 分钟观测窗口统计稳态分布。
- `replay_ms`: 变更前确认监控指标与告警路由均已对齐。

## 权衡说明

围绕重放开销控制、不可变日志与投影重建三项指标做显式取舍；若出现异常波动，优先回退参数再做离线采样对比。
