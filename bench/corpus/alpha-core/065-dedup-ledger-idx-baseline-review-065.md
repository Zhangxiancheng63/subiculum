---
title: '账务流水唯一约束防并发重记（基线配置评审 #65）'
canonical_id: alpha-core/065-dedup-ledger-idx-baseline-review-065.md
note_type: design
status: active
tags:
- ledger
- idempotency
- baseline-review
aliases:
- biz_ref_no 基线配置评审
- 分布式事务 r065
summary: 针对 svc-order 的分布式事务场景，给出生产环境的推荐阈值范围、变更审批前置条件与回滚验证项。
---

## 适用范围与基线

本文覆盖 `svc-order` 与上游 `svc-inventory` 交互时的分布式事务规范（基线号 `r065`，示例探针地址 `203.0.113.8`）。

## 关键参数

- `biz_ref_no`: 建议在常规 `800` QPS 档位维持保守余量，禁止未经压测直接放开上限。
- `UNIQUE_VIOLATION_23505`: 配合 `30` 分钟观测窗口统计稳态分布。
- `on_conflict_do_nothing`: 变更前确认监控指标与告警路由均已对齐。

## 权衡说明

围绕数据库兜底、自然键幂等与资金零差错三项指标做显式取舍；若出现异常波动，优先回退参数再做离线采样对比。
