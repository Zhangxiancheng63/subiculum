---
title: '构建流水线分层缓存命中率优化（基线配置评审 #16）'
canonical_id: gamma-ops/016-ci-build-cache-baseline-review-016.md
note_type: guide
status: active
tags:
- cicd
- build
- baseline-review
aliases:
- cache_key_lockhash 基线配置评审
- CI/CD r016
summary: 针对 k8s-scheduler 的CI/CD场景，给出生产环境的推荐阈值范围、变更审批前置条件与回滚验证项。
---

## 适用范围与基线

本文覆盖 `k8s-scheduler` 与上游 `ci-builder` 交互时的CI/CD规范（基线号 `r016`，示例探针地址 `192.0.2.10`）。

## 关键参数

- `cache_key_lockhash`: 建议在常规 `800` QPS 档位维持保守余量，禁止未经压测直接放开上限。
- `remote_cache_ro`: 配合 `5` 分钟观测窗口统计稳态分布。
- `layer_reuse_pct`: 变更前确认监控指标与告警路由均已对齐。

## 权衡说明

围绕依赖与源码解耦、缓存投毒防范与构建时长压缩三项指标做显式取舍；若出现异常波动，优先回退参数再做离线采样对比。
