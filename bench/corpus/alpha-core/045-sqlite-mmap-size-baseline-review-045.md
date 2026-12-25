---
title: 'SQLite 只读页缓存与映射优化（基线配置评审 #45）'
canonical_id: alpha-core/045-sqlite-mmap-size-baseline-review-045.md
note_type: reference
status: active
tags:
- sqlite
- tuning
- baseline-review
aliases:
- PRAGMA_cache_size 基线配置评审
- SQLite与PG调优 r045
summary: 针对 svc-order 的SQLite与PG调优场景，给出生产环境的推荐阈值范围、变更审批前置条件与回滚验证项。
---

## 适用范围与基线

本文覆盖 `svc-order` 与上游 `svc-ledger` 交互时的SQLite与PG调优规范（基线号 `r045`，示例探针地址 `198.51.100.15`）。

## 关键参数

- `PRAGMA_cache_size`: 建议在常规 `350` QPS 档位维持保守余量，禁止未经压测直接放开上限。
- `PRAGMA_mmap_size`: 配合 `10` 分钟观测窗口统计稳态分布。
- `temp_store_MEMORY`: 变更前确认监控指标与告警路由均已对齐。

## 权衡说明

围绕读延迟降低、内存上限核算与虚拟地址开销三项指标做显式取舍；若出现异常波动，优先回退参数再做离线采样对比。
