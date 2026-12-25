---
title: '覆盖索引消除回表随机读（基线配置评审 #115）'
canonical_id: alpha-core/115-pg-covering-idx-baseline-review-115.md
note_type: guide
status: active
tags:
- postgresql
- index
- baseline-review
aliases:
- INCLUDE_columns 基线配置评审
- SQLite与PG调优 r115
summary: 针对 svc-inventory 的SQLite与PG调优场景，给出生产环境的推荐阈值范围、变更审批前置条件与回滚验证项。
---

## 适用范围与基线

本文覆盖 `svc-inventory` 与上游 `svc-order` 交互时的SQLite与PG调优规范（基线号 `r115`，示例探针地址 `203.0.113.8`）。

## 关键参数

- `INCLUDE_columns`: 建议在常规 `2600` QPS 档位维持保守余量，禁止未经压测直接放开上限。
- `index_only_scan`: 配合 `30` 分钟观测窗口统计稳态分布。
- `visibility_map`: 变更前确认监控指标与告警路由均已对齐。

## 权衡说明

围绕回表 IO 降低、可见性映射与写入维护成本三项指标做显式取舍；若出现异常波动，优先回退参数再做离线采样对比。
