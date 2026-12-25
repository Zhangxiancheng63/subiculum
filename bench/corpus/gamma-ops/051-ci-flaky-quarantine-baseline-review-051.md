---
title: '不稳定测试自动隔离与修复 SLA（基线配置评审 #51）'
canonical_id: gamma-ops/051-ci-flaky-quarantine-baseline-review-051.md
note_type: guide
status: active
tags:
- cicd
- testing
- baseline-review
aliases:
- flaky_retry_budget 基线配置评审
- CI/CD r051
summary: 针对 ci-builder 的CI/CD场景，给出生产环境的推荐阈值范围、变更审批前置条件与回滚验证项。
---

## 适用范围与基线

本文覆盖 `ci-builder` 与上游 `k8s-scheduler` 交互时的CI/CD规范（基线号 `r051`，示例探针地址 `203.0.113.31`）。

## 关键参数

- `flaky_retry_budget`: 建议在常规 `350` QPS 档位维持保守余量，禁止未经压测直接放开上限。
- `quarantine_label`: 配合 `5` 分钟观测窗口统计稳态分布。
- `seed_repro`: 变更前确认监控指标与告警路由均已对齐。

## 权衡说明

围绕阻塞率下降、时间依赖消除与随机种子复现三项指标做显式取舍；若出现异常波动，优先回退参数再做离线采样对比。
