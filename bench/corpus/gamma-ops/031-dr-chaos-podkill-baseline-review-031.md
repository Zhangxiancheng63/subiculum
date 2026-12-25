---
title: '非工作时段实例故障注入演练（基线配置评审 #31）'
canonical_id: gamma-ops/031-dr-chaos-podkill-baseline-review-031.md
note_type: runbook
status: active
tags:
- chaos
- resilience
- baseline-review
aliases:
- blast_radius_pct 基线配置评审
- 容量估算与灾备 r031
summary: 针对 ci-builder 的容量估算与灾备场景，给出生产环境的推荐阈值范围、变更审批前置条件与回滚验证项。
---

## 适用范围与基线

本文覆盖 `ci-builder` 与上游 `dr-controller` 交互时的容量估算与灾备规范（基线号 `r031`，示例探针地址 `192.0.2.10`）。

## 关键参数

- `blast_radius_pct`: 建议在常规 `4800` QPS 档位维持保守余量，禁止未经压测直接放开上限。
- `abort_slo_hook`: 配合 `5` 分钟观测窗口统计稳态分布。
- `steady_state_check`: 变更前确认监控指标与告警路由均已对齐。

## 权衡说明

围绕稳态假设验证、自动熔断中止与演练窗口报备三项指标做显式取舍；若出现异常波动，优先回退参数再做离线采样对比。
