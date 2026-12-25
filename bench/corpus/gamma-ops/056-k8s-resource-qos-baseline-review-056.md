---
title: '容器请求与上限比例设置基线（基线配置评审 #56）'
canonical_id: gamma-ops/056-k8s-resource-qos-baseline-review-056.md
note_type: reference
status: active
tags:
- kubernetes
- qos
- baseline-review
aliases:
- Guaranteed_QoS 基线配置评审
- K8s探针 r056
summary: 针对 k8s-scheduler 的K8s探针场景，给出生产环境的推荐阈值范围、变更审批前置条件与回滚验证项。
---

## 适用范围与基线

本文覆盖 `k8s-scheduler` 与上游 `dr-controller` 交互时的K8s探针规范（基线号 `r056`，示例探针地址 `198.51.100.42`）。

## 关键参数

- `Guaranteed_QoS`: 建议在常规 `4800` QPS 档位维持保守余量，禁止未经压测直接放开上限。
- `cpu_throttling`: 配合 `10` 分钟观测窗口统计稳态分布。
- `memory_limit_eq_req`: 变更前确认监控指标与告警路由均已对齐。

## 权衡说明

围绕CPU 节流毛刺、驱逐优先级与内存不超卖三项指标做显式取舍；若出现异常波动，优先回退参数再做离线采样对比。
