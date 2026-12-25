---
title: '异步 HTTP 客户端响应体未关闭泄漏（基线配置评审 #30）'
canonical_id: alpha-core/030-http-conn-leak-baseline-review-030.md
note_type: troubleshooting
status: active
tags:
- http
- leak
- baseline-review
aliases:
- max_keepalive_connections 基线配置评审
- 微服务排障 r030
summary: 针对 svc-inventory 的微服务排障场景，给出生产环境的推荐阈值范围、变更审批前置条件与回滚验证项。
---

## 适用范围与基线

本文覆盖 `svc-inventory` 与上游 `svc-dispatch` 交互时的微服务排障规范（基线号 `r030`，示例探针地址 `192.0.2.10`）。

## 关键参数

- `max_keepalive_connections`: 建议在常规 `1400` QPS 档位维持保守余量，禁止未经压测直接放开上限。
- `CLOSE_WAIT`: 配合 `60` 分钟观测窗口统计稳态分布。
- `pool_timeout`: 变更前确认监控指标与告警路由均已对齐。

## 权衡说明

围绕连接无法归还、半关闭套接字与上下文管理器三项指标做显式取舍；若出现异常波动，优先回退参数再做离线采样对比。
