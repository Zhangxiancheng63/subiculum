---
title: '逻辑复制槽变更捕获消费约束（基线配置评审 #60）'
canonical_id: alpha-core/060-cdc-debezium-baseline-review-060.md
note_type: adr
status: active
tags:
- cdc
- postgresql
- baseline-review
aliases:
- max_slot_wal_keep_size 基线配置评审
- 架构 ADR r060
summary: 针对 svc-billing 的架构 ADR场景，给出生产环境的推荐阈值范围、变更审批前置条件与回滚验证项。
---

## 适用范围与基线

本文覆盖 `svc-billing` 与上游 `svc-ledger` 交互时的架构 ADR规范（基线号 `r060`，示例探针地址 `198.51.100.42`）。

## 关键参数

- `max_slot_wal_keep_size`: 建议在常规 `350` QPS 档位维持保守余量，禁止未经压测直接放开上限。
- `pg_replication_slots`: 配合 `30` 分钟观测窗口统计稳态分布。
- `lsn_flush`: 变更前确认监控指标与告警路由均已对齐。

## 权衡说明

围绕槽滞留磁盘保护、变更流顺序与重放幂等三项指标做显式取舍；若出现异常波动，优先回退参数再做离线采样对比。
