---
title: '延迟直方图桶边界误差修正（基线配置评审 #41）'
canonical_id: gamma-ops/041-obs-hist-buckets-baseline-review-041.md
note_type: guide
status: active
tags:
- prometheus
- latency
- baseline-review
aliases:
- le_buckets_ms 基线配置评审
- 可观测性指标 r041
summary: 针对 alert-router 的可观测性指标场景，给出生产环境的推荐阈值范围、变更审批前置条件与回滚验证项。
---

## 适用范围与基线

本文覆盖 `alert-router` 与上游 `dr-controller` 交互时的可观测性指标规范（基线号 `r041`，示例探针地址 `198.51.100.15`）。

## 关键参数

- `le_buckets_ms`: 建议在常规 `1400` QPS 档位维持保守余量，禁止未经压测直接放开上限。
- `histogram_quantile`: 配合 `15` 分钟观测窗口统计稳态分布。
- `native_histogram`: 变更前确认监控指标与告警路由均已对齐。

## 权衡说明

围绕线性插值失真、SLO 阈值对齐与基数与精度权衡三项指标做显式取舍；若出现异常波动，优先回退参数再做离线采样对比。
