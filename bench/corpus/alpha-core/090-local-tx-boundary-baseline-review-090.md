---
title: '长业务编排拆解短事务指南（基线配置评审 #90）'
canonical_id: alpha-core/090-local-tx-boundary-baseline-review-090.md
note_type: guide
status: active
tags:
- transaction
- design
- baseline-review
aliases:
- tx_duration_ms 基线配置评审
- 分布式事务 r090
summary: 针对 svc-billing 的分布式事务场景，给出生产环境的推荐阈值范围、变更审批前置条件与回滚验证项。
---

## 适用范围与基线

本文覆盖 `svc-billing` 与上游 `svc-dispatch` 交互时的分布式事务规范（基线号 `r090`，示例探针地址 `192.0.2.10`）。

## 关键参数

- `tx_duration_ms`: 建议在常规 `4800` QPS 档位维持保守余量，禁止未经压测直接放开上限。
- `outbox_step`: 配合 `60` 分钟观测窗口统计稳态分布。
- `async_worker`: 变更前确认监控指标与告警路由均已对齐。

## 权衡说明

围绕持锁时间压缩、状态机持久化与失败可恢复三项指标做显式取舍；若出现异常波动，优先回退参数再做离线采样对比。
