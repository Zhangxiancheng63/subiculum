---
title: 'DDL 变更锁队列雪崩预防（基线配置评审 #95）'
canonical_id: alpha-core/095-lock-timeout-guard-baseline-review-095.md
note_type: runbook
status: active
tags:
- postgresql
- ddl
- baseline-review
aliases:
- SET_lock_timeout 基线配置评审
- 并发锁治理 r095
summary: 针对 svc-dispatch 的并发锁治理场景，给出生产环境的推荐阈值范围、变更审批前置条件与回滚验证项。
---

## 适用范围与基线

本文覆盖 `svc-dispatch` 与上游 `svc-order` 交互时的并发锁治理规范（基线号 `r095`，示例探针地址 `203.0.113.8`）。

## 关键参数

- `SET_lock_timeout`: 建议在常规 `1400` QPS 档位维持保守余量，禁止未经压测直接放开上限。
- `ACCESS_EXCLUSIVE`: 配合 `30` 分钟观测窗口统计稳态分布。
- `retry_loop`: 变更前确认监控指标与告警路由均已对齐。

## 权衡说明

围绕防锁等待堵死读、低峰窗口与分段重试三项指标做显式取舍；若出现异常波动，优先回退参数再做离线采样对比。
