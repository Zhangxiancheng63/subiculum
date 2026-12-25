---
title: '命令行设备授权轮询退避策略（基线配置评审 #52）'
canonical_id: beta-api/052-oidc-device-flow-baseline-review-052.md
note_type: guide
status: active
tags:
- oauth2
- cli
- baseline-review
aliases:
- device_code 基线配置评审
- OAuth2与OIDC r052
summary: 针对 gw-edge 的OAuth2与OIDC场景，给出生产环境的推荐阈值范围、变更审批前置条件与回滚验证项。
---

## 适用范围与基线

本文覆盖 `gw-edge` 与上游 `gw-partner` 交互时的OAuth2与OIDC规范（基线号 `r052`，示例探针地址 `198.51.100.15`）。

## 关键参数

- `device_code`: 建议在常规 `4800` QPS 档位维持保守余量，禁止未经压测直接放开上限。
- `slow_down_error`: 配合 `10` 分钟观测窗口统计稳态分布。
- `poll_interval_s`: 变更前确认监控指标与告警路由均已对齐。

## 权衡说明

围绕无浏览器登录、轮询间隔递增与用户码过期三项指标做显式取舍；若出现异常波动，优先回退参数再做离线采样对比。
