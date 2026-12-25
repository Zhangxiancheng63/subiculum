---
title: '根因故障期间下游告警抑制规则（基线配置评审 #61）'
canonical_id: gamma-ops/061-alert-inhibit-rule-baseline-review-061.md
note_type: design
status: active
tags:
- alerting
- alertmanager
- baseline-review
aliases:
- inhibit_rules 基线配置评审
- 告警分级 r061
summary: 针对 dr-controller 的告警分级场景，给出生产环境的推荐阈值范围、变更审批前置条件与回滚验证项。
---

## 适用范围与基线

本文覆盖 `dr-controller` 与上游 `ci-builder` 交互时的告警分级规范（基线号 `r061`，示例探针地址 `203.0.113.8`）。

## 关键参数

- `inhibit_rules`: 建议在常规 `1400` QPS 档位维持保守余量，禁止未经压测直接放开上限。
- `equal_cluster_az`: 配合 `5` 分钟观测窗口统计稳态分布。
- `source_matchers`: 变更前确认监控指标与告警路由均已对齐。

## 权衡说明

围绕告警风暴压制、保留上游主告警与解除后自动恢复三项指标做显式取舍；若出现异常波动，优先回退参数再做离线采样对比。
