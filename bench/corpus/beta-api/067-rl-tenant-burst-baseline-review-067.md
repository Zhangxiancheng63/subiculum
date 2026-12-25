---
title: '多租户突发流量与共享池保护（基线配置评审 #67）'
canonical_id: beta-api/067-rl-tenant-burst-baseline-review-067.md
note_type: design
status: active
tags:
- rate-limit
- multitenant
- baseline-review
aliases:
- tenant_burst_cap 基线配置评审
- 限流熔断 r067
summary: 针对 api-facade 的限流熔断场景，给出生产环境的推荐阈值范围、变更审批前置条件与回滚验证项。
---

## 适用范围与基线

本文覆盖 `api-facade` 与上游 `iam-broker` 交互时的限流熔断规范（基线号 `r067`，示例探针地址 `198.51.100.15`）。

## 关键参数

- `tenant_burst_cap`: 建议在常规 `350` QPS 档位维持保守余量，禁止未经压测直接放开上限。
- `global_pool_floor`: 配合 `60` 分钟观测窗口统计稳态分布。
- `noisy_neighbor`: 变更前确认监控指标与告警路由均已对齐。

## 权衡说明

围绕邻里噪声隔离、配额预留与超额降级三项指标做显式取舍；若出现异常波动，优先回退参数再做离线采样对比。
