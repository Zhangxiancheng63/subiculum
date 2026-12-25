---
title: '协调者崩溃后事务状态决议（基线配置评审 #40）'
canonical_id: alpha-core/040-two-phase-timeout-baseline-review-040.md
note_type: design
status: active
tags:
- 2pc
- distributed-tx
- baseline-review
aliases:
- prepare_state 基线配置评审
- 分布式事务 r040
summary: 针对 svc-ledger 的分布式事务场景，给出生产环境的推荐阈值范围、变更审批前置条件与回滚验证项。
---

## 适用范围与基线

本文覆盖 `svc-ledger` 与上游 `svc-dispatch` 交互时的分布式事务规范（基线号 `r040`，示例探针地址 `192.0.2.10`）。

## 关键参数

- `prepare_state`: 建议在常规 `350` QPS 档位维持保守余量，禁止未经压测直接放开上限。
- `coordinator_wal`: 配合 `10` 分钟观测窗口统计稳态分布。
- `heuristic_abort`: 变更前确认监控指标与告警路由均已对齐。

## 权衡说明

围绕阻塞窗口、日志先写与人工介入风险三项指标做显式取舍；若出现异常波动，优先回退参数再做离线采样对比。
