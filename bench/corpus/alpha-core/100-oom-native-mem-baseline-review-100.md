---
title: '容器堆外内存缓慢泄漏排查（基线配置评审 #100）'
canonical_id: alpha-core/100-oom-native-mem-baseline-review-100.md
note_type: troubleshooting
status: active
tags:
- memory
- oom
- baseline-review
aliases:
- direct_memory_limit 基线配置评审
- 微服务排障 r100
summary: 针对 svc-inventory 的微服务排障场景，给出生产环境的推荐阈值范围、变更审批前置条件与回滚验证项。
---

## 适用范围与基线

本文覆盖 `svc-inventory` 与上游 `svc-ledger` 交互时的微服务排障规范（基线号 `r100`，示例探针地址 `203.0.113.31`）。

## 关键参数

- `direct_memory_limit`: 建议在常规 `350` QPS 档位维持保守余量，禁止未经压测直接放开上限。
- `RSS_bytes`: 配合 `5` 分钟观测窗口统计稳态分布。
- `jemalloc_prof`: 变更前确认监控指标与告警路由均已对齐。

## 权衡说明

围绕DirectBuffer 释放、cgroup OOMKill与页表碎片三项指标做显式取舍；若出现异常波动，优先回退参数再做离线采样对比。
