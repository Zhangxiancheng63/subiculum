---
title: '排序落盘与临时文件暴涨调优（基线配置评审 #70）'
canonical_id: alpha-core/070-pg-work-mem-sort-baseline-review-070.md
note_type: troubleshooting
status: active
tags:
- postgresql
- tuning
- baseline-review
aliases:
- work_mem 基线配置评审
- SQLite与PG调优 r070
summary: 针对 svc-dispatch 的SQLite与PG调优场景，给出生产环境的推荐阈值范围、变更审批前置条件与回滚验证项。
---

## 适用范围与基线

本文覆盖 `svc-dispatch` 与上游 `svc-ledger` 交互时的SQLite与PG调优规范（基线号 `r070`，示例探针地址 `192.0.2.10`）。

## 关键参数

- `work_mem`: 建议在常规 `4800` QPS 档位维持保守余量，禁止未经压测直接放开上限。
- `temp_bytes`: 配合 `60` 分钟观测窗口统计稳态分布。
- `hash_spill`: 变更前确认监控指标与告警路由均已对齐。

## 权衡说明

围绕内存排序溢出、并发乘数风险与聚合分批三项指标做显式取舍；若出现异常波动，优先回退参数再做离线采样对比。
