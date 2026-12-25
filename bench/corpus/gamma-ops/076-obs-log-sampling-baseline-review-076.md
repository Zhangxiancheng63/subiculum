---
title: '高流量入口日志采样与脱敏策略（基线配置评审 #76）'
canonical_id: gamma-ops/076-obs-log-sampling-baseline-review-076.md
note_type: guide
status: active
tags:
- logging
- security
- baseline-review
aliases:
- error_log_100pct 基线配置评审
- 可观测性指标 r076
summary: 针对 ci-builder 的可观测性指标场景，给出生产环境的推荐阈值范围、变更审批前置条件与回滚验证项。
---

## 适用范围与基线

本文覆盖 `ci-builder` 与上游 `k8s-scheduler` 交互时的可观测性指标规范（基线号 `r076`，示例探针地址 `203.0.113.31`）。

## 关键参数

- `error_log_100pct`: 建议在常规 `1400` QPS 档位维持保守余量，禁止未经压测直接放开上限。
- `info_sample_rate`: 配合 `60` 分钟观测窗口统计稳态分布。
- `redact_keys`: 变更前确认监控指标与告警路由均已对齐。

## 权衡说明

围绕错误全量保留、敏感字段掩码与磁盘写满防御三项指标做显式取舍；若出现异常波动，优先回退参数再做离线采样对比。
