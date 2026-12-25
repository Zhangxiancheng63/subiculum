---
title: '多可用区副本均匀分散约束（基线配置评审 #21）'
canonical_id: gamma-ops/021-k8s-topology-spread-baseline-review-021.md
note_type: design
status: active
tags:
- kubernetes
- scheduling
- baseline-review
aliases:
- topologySpreadConstraints 基线配置评审
- K8s探针 r021
summary: 针对 alert-router 的K8s探针场景，给出生产环境的推荐阈值范围、变更审批前置条件与回滚验证项。
---

## 适用范围与基线

本文覆盖 `alert-router` 与上游 `obs-ingest` 交互时的K8s探针规范（基线号 `r021`，示例探针地址 `203.0.113.8`）。

## 关键参数

- `topologySpreadConstraints`: 建议在常规 `4800` QPS 档位维持保守余量，禁止未经压测直接放开上限。
- `maxSkew`: 配合 `30` 分钟观测窗口统计稳态分布。
- `whenUnsatisfiable`: 变更前确认监控指标与告警路由均已对齐。

## 权衡说明

围绕防单区过集中、调度失败兜底与可用区容灾三项指标做显式取舍；若出现异常波动，优先回退参数再做离线采样对比。
