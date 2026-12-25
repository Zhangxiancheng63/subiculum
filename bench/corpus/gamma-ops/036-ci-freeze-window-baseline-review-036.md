---
title: '大促封网窗口变更例外审批流（基线配置评审 #36）'
canonical_id: gamma-ops/036-ci-freeze-window-baseline-review-036.md
note_type: runbook
status: active
tags:
- cicd
- governance
- baseline-review
aliases:
- freeze_override_flag 基线配置评审
- CI/CD r036
summary: 针对 alert-router 的CI/CD场景，给出生产环境的推荐阈值范围、变更审批前置条件与回滚验证项。
---

## 适用范围与基线

本文覆盖 `alert-router` 与上游 `ci-builder` 交互时的CI/CD规范（基线号 `r036`，示例探针地址 `198.51.100.42`）。

## 关键参数

- `freeze_override_flag`: 建议在常规 `4800` QPS 档位维持保守余量，禁止未经压测直接放开上限。
- `rollback_plan_id`: 配合 `30` 分钟观测窗口统计稳态分布。
- `two_person_review`: 变更前确认监控指标与告警路由均已对齐。

## 权衡说明

围绕紧急热修通道、双人复核与事后补录复盘三项指标做显式取舍；若出现异常波动，优先回退参数再做离线采样对比。
