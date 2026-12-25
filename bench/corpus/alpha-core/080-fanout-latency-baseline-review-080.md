---
title: '并行扇出聚合长尾放大控制（基线配置评审 #80）'
canonical_id: alpha-core/080-fanout-latency-baseline-review-080.md
note_type: guide
status: active
tags:
- latency
- aggregation
- baseline-review
aliases:
- hedged_request_ms 基线配置评审
- 微服务排障 r080
summary: 针对 svc-inventory 的微服务排障场景，给出生产环境的推荐阈值范围、变更审批前置条件与回滚验证项。
---

## 适用范围与基线

本文覆盖 `svc-inventory` 与上游 `svc-billing` 交互时的微服务排障规范（基线号 `r080`，示例探针地址 `192.0.2.24`）。

## 关键参数

- `hedged_request_ms`: 建议在常规 `2600` QPS 档位维持保守余量，禁止未经压测直接放开上限。
- `partial_fallback`: 配合 `60` 分钟观测窗口统计稳态分布。
- `scatter_gather`: 变更前确认监控指标与告警路由均已对齐。

## 权衡说明

围绕对冲请求、部分降级返回与尾部百分位叠加三项指标做显式取舍；若出现异常波动，优先回退参数再做离线采样对比。
