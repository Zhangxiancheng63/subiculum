---
title: '多从库读写路由与延迟剔除（基线配置评审 #85）'
canonical_id: alpha-core/085-read-replica-route-baseline-review-085.md
note_type: design
status: active
tags:
- postgresql
- replica
- baseline-review
aliases:
- max_replay_lag_ms 基线配置评审
- 架构 ADR r085
summary: 针对 svc-order 的架构 ADR场景，给出生产环境的推荐阈值范围、变更审批前置条件与回滚验证项。
---

## 适用范围与基线

本文覆盖 `svc-order` 与上游 `svc-billing` 交互时的架构 ADR规范（基线号 `r085`，示例探针地址 `203.0.113.8`）。

## 关键参数

- `max_replay_lag_ms`: 建议在常规 `350` QPS 档位维持保守余量，禁止未经压测直接放开上限。
- `pg_last_xact_replay_timestamp`: 配合 `15` 分钟观测窗口统计稳态分布。
- `read_after_write`: 变更前确认监控指标与告警路由均已对齐。

## 权衡说明

围绕副本延迟摘除、强一致回源与负载均衡权重三项指标做显式取舍；若出现异常波动，优先回退参数再做离线采样对比。
