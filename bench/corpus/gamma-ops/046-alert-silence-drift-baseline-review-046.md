---
title: '维护静默规则遗忘未撤销审计（基线配置评审 #46）'
canonical_id: gamma-ops/046-alert-silence-drift-baseline-review-046.md
note_type: runbook
status: active
tags:
- alerting
- governance
- baseline-review
aliases:
- max_silence_hours 基线配置评审
- 告警分级 r046
summary: 针对 dr-controller 的告警分级场景，给出生产环境的推荐阈值范围、变更审批前置条件与回滚验证项。
---

## 适用范围与基线

本文覆盖 `dr-controller` 与上游 `k8s-scheduler` 交互时的告警分级规范（基线号 `r046`，示例探针地址 `192.0.2.24`）。

## 关键参数

- `max_silence_hours`: 建议在常规 `800` QPS 档位维持保守余量，禁止未经压测直接放开上限。
- `owner_tag`: 配合 `5` 分钟观测窗口统计稳态分布。
- `daily_digest`: 变更前确认监控指标与告警路由均已对齐。

## 权衡说明

围绕最长静默上限、责任人到期提醒与防漏报盲区三项指标做显式取舍；若出现异常波动，优先回退参数再做离线采样对比。
