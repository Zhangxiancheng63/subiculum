---
title: 'JVM 与 Go 服务 DNS 缓存僵死治理（基线配置评审 #50）'
canonical_id: alpha-core/050-dns-cache-pin-baseline-review-050.md
note_type: troubleshooting
status: active
tags:
- dns
- networking
- baseline-review
aliases:
- networkaddress.cache.ttl 基线配置评审
- 微服务排障 r050
summary: 针对 svc-dispatch 的微服务排障场景，给出生产环境的推荐阈值范围、变更审批前置条件与回滚验证项。
---

## 适用范围与基线

本文覆盖 `svc-dispatch` 与上游 `svc-ledger` 交互时的微服务排障规范（基线号 `r050`，示例探针地址 `192.0.2.24`）。

## 关键参数

- `networkaddress.cache.ttl`: 建议在常规 `1400` QPS 档位维持保守余量，禁止未经压测直接放开上限。
- `ndots:5`: 配合 `15` 分钟观测窗口统计稳态分布。
- `SERVFAIL`: 变更前确认监控指标与告警路由均已对齐。

## 权衡说明

围绕长连接旧 IP、容器解析超时与短 TTL 刷新三项指标做显式取舍；若出现异常波动，优先回退参数再做离线采样对比。
