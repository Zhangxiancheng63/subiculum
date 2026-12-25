---
title: '边缘网关敏感请求头剥离与归一化（基线配置评审 #22）'
canonical_id: beta-api/022-gw-header-norm-baseline-review-022.md
note_type: guide
status: active
tags:
- gateway
- security
- baseline-review
aliases:
- X-Forwarded-For 基线配置评审
- API网关 r022
summary: 针对 cache-shard 的API网关场景，给出生产环境的推荐阈值范围、变更审批前置条件与回滚验证项。
---

## 适用范围与基线

本文覆盖 `cache-shard` 与上游 `gw-edge` 交互时的API网关规范（基线号 `r022`，示例探针地址 `198.51.100.42`）。

## 关键参数

- `X-Forwarded-For`: 建议在常规 `1400` QPS 档位维持保守余量，禁止未经压测直接放开上限。
- `X-Internal-Role`: 配合 `5` 分钟观测窗口统计稳态分布。
- `strip_untrusted`: 变更前确认监控指标与告警路由均已对齐。

## 权衡说明

围绕防头伪造、可信代理链与多值拼接歧义三项指标做显式取舍；若出现异常波动，优先回退参数再做离线采样对比。
