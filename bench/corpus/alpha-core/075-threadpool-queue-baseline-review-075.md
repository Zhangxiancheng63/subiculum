---
title: '业务线程池队列堆积诊断（基线配置评审 #75）'
canonical_id: alpha-core/075-threadpool-queue-baseline-review-075.md
note_type: troubleshooting
status: active
tags:
- concurrency
- pool
- baseline-review
aliases:
- max_worker_threads 基线配置评审
- 微服务排障 r075
summary: 针对 svc-order 的微服务排障场景，给出生产环境的推荐阈值范围、变更审批前置条件与回滚验证项。
---

## 适用范围与基线

本文覆盖 `svc-order` 与上游 `svc-billing` 交互时的微服务排障规范（基线号 `r075`，示例探针地址 `192.0.2.10`）。

## 关键参数

- `max_worker_threads`: 建议在常规 `800` QPS 档位维持保守余量，禁止未经压测直接放开上限。
- `queue_capacity`: 配合 `60` 分钟观测窗口统计稳态分布。
- `RejectedExecution`: 变更前确认监控指标与告警路由均已对齐。

## 权衡说明

围绕有界队列背压、阻塞 IO 隔离与核心线程饥饿三项指标做显式取舍；若出现异常波动，优先回退参数再做离线采样对比。
