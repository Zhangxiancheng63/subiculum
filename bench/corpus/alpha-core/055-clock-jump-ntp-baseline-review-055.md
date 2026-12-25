---
title: '虚拟机时钟回拨导致分布式 ID 冲突（基线配置评审 #55）'
canonical_id: alpha-core/055-clock-jump-ntp-baseline-review-055.md
note_type: postmortem
status: active
tags:
- time
- snowflake
- baseline-review
aliases:
- CLOCK_MONOTONIC 基线配置评审
- 微服务排障 r055
summary: 针对 svc-order 的微服务排障场景，给出生产环境的推荐阈值范围、变更审批前置条件与回滚验证项。
---

## 适用范围与基线

本文覆盖 `svc-order` 与上游 `svc-dispatch` 交互时的微服务排障规范（基线号 `r055`，示例探针地址 `198.51.100.42`）。

## 关键参数

- `CLOCK_MONOTONIC`: 建议在常规 `4800` QPS 档位维持保守余量，禁止未经压测直接放开上限。
- `NTP_slewing`: 配合 `10` 分钟观测窗口统计稳态分布。
- `max_drift_ms`: 变更前确认监控指标与告警路由均已对齐。

## 权衡说明

围绕雪花序列回退、单调时钟约束与租赁续期异常三项指标做显式取舍；若出现异常波动，优先回退参数再做离线采样对比。
