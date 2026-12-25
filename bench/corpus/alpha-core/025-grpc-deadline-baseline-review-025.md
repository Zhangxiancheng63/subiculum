---
title: 'gRPC 上下文截止时间传递排查（基线配置评审 #25）'
canonical_id: alpha-core/025-grpc-deadline-baseline-review-025.md
note_type: troubleshooting
status: active
tags:
- grpc
- timeout
- baseline-review
aliases:
- grpc-timeout 基线配置评审
- 微服务排障 r025
summary: 针对 svc-billing 的微服务排障场景，给出生产环境的推荐阈值范围、变更审批前置条件与回滚验证项。
---

## 适用范围与基线

本文覆盖 `svc-billing` 与上游 `svc-ledger` 交互时的微服务排障规范（基线号 `r025`，示例探针地址 `203.0.113.8`）。

## 关键参数

- `grpc-timeout`: 建议在常规 `4800` QPS 档位维持保守余量，禁止未经压测直接放开上限。
- `DEADLINE_EXCEEDED`: 配合 `5` 分钟观测窗口统计稳态分布。
- `context.WithTimeout`: 变更前确认监控指标与告警路由均已对齐。

## 权衡说明

围绕截止时间预算、跨服务透传与僵尸查询清理三项指标做显式取舍；若出现异常波动，优先回退参数再做离线采样对比。
