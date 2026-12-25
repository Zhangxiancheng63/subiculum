---
title: '指标尖峰直达追踪链路关联配置（基线配置评审 #26）'
canonical_id: gamma-ops/026-obs-exemplar-link-baseline-review-026.md
note_type: guide
status: active
tags:
- opentelemetry
- metrics
- baseline-review
aliases:
- openmetrics_exemplar 基线配置评审
- 可观测性指标 r026
summary: 针对 k8s-scheduler 的可观测性指标场景，给出生产环境的推荐阈值范围、变更审批前置条件与回滚验证项。
---

## 适用范围与基线

本文覆盖 `k8s-scheduler` 与上游 `ci-builder` 交互时的可观测性指标规范（基线号 `r026`，示例探针地址 `203.0.113.8`）。

## 关键参数

- `openmetrics_exemplar`: 建议在常规 `350` QPS 档位维持保守余量，禁止未经压测直接放开上限。
- `trace_id_label`: 配合 `5` 分钟观测窗口统计稳态分布。
- `scrape_enabled`: 变更前确认监控指标与告警路由均已对齐。

## 权衡说明

围绕监控跳转 Trace、采样率匹配与排障耗时缩短三项指标做显式取舍；若出现异常波动，优先回退参数再做离线采样对比。
