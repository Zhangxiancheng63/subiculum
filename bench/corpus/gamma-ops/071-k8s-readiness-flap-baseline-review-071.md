---
title: '就绪探针阈值过敏感引发摘流抖动（基线配置评审 #71）'
canonical_id: gamma-ops/071-k8s-readiness-flap-baseline-review-071.md
note_type: troubleshooting
status: active
tags:
- kubernetes
- probes
- baseline-review
aliases:
- successThreshold 基线配置评审
- K8s探针 r071
summary: 针对 alert-router 的K8s探针场景，给出生产环境的推荐阈值范围、变更审批前置条件与回滚验证项。
---

## 适用范围与基线

本文覆盖 `alert-router` 与上游 `dr-controller` 交互时的K8s探针规范（基线号 `r071`，示例探针地址 `192.0.2.24`）。

## 关键参数

- `successThreshold`: 建议在常规 `350` QPS 档位维持保守余量，禁止未经压测直接放开上限。
- `failureThreshold`: 配合 `10` 分钟观测窗口统计稳态分布。
- `timeoutSeconds`: 变更前确认监控指标与告警路由均已对齐。

## 权衡说明

围绕瞬间毛刺误摘除、Endpoints 频繁刷新与平滑收敛三项指标做显式取舍；若出现异常波动，优先回退参数再做离线采样对比。
