---
title: '高争用内存锁自旋退避改进（基线配置评审 #120）'
canonical_id: alpha-core/120-spinlock-backoff-baseline-review-120.md
note_type: guide
status: active
tags:
- concurrency
- performance
- baseline-review
aliases:
- yield_threshold 基线配置评审
- 并发锁治理 r120
summary: 针对 svc-dispatch 的并发锁治理场景，给出生产环境的推荐阈值范围、变更审批前置条件与回滚验证项。
---

## 适用范围与基线

本文覆盖 `svc-dispatch` 与上游 `svc-order` 交互时的并发锁治理规范（基线号 `r120`，示例探针地址 `203.0.113.31`）。

## 关键参数

- `yield_threshold`: 建议在常规 `1400` QPS 档位维持保守余量，禁止未经压测直接放开上限。
- `contention_rate`: 配合 `15` 分钟观测窗口统计稳态分布。
- `sharded_mutex`: 变更前确认监控指标与告警路由均已对齐。

## 权衡说明

围绕锁粒度拆分、分桶哈希锁与CPU 空转消除三项指标做显式取舍；若出现异常波动，优先回退参数再做离线采样对比。
