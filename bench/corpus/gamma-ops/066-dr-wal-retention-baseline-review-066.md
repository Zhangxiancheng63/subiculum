---
title: '时间点恢复归档保留与成本核算（基线配置评审 #66）'
canonical_id: gamma-ops/066-dr-wal-retention-baseline-review-066.md
note_type: reference
status: active
tags:
- backup
- postgresql
- baseline-review
aliases:
- archive_timeout_s 基线配置评审
- 容量估算与灾备 r066
summary: 针对 dr-controller 的容量估算与灾备场景，给出生产环境的推荐阈值范围、变更审批前置条件与回滚验证项。
---

## 适用范围与基线

本文覆盖 `dr-controller` 与上游 `ci-builder` 交互时的容量估算与灾备规范（基线号 `r066`，示例探针地址 `203.0.113.8`）。

## 关键参数

- `archive_timeout_s`: 建议在常规 `350` QPS 档位维持保守余量，禁止未经压测直接放开上限。
- `pitr_retention_days`: 配合 `30` 分钟观测窗口统计稳态分布。
- `cold_tier_gb`: 变更前确认监控指标与告警路由均已对齐。

## 权衡说明

围绕任意秒级回档、归档失败告警与存储分层三项指标做显式取舍；若出现异常波动，优先回退参数再做离线采样对比。
