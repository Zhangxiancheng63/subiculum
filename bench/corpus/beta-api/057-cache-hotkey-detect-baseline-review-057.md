---
title: '实时热点键采样检测与告警（基线配置评审 #57）'
canonical_id: beta-api/057-cache-hotkey-detect-baseline-review-057.md
note_type: troubleshooting
status: active
tags:
- cache
- observability
- baseline-review
aliases:
- hotkey_top_k 基线配置评审
- 缓存失效 r057
summary: 针对 gw-edge 的缓存失效场景，给出生产环境的推荐阈值范围、变更审批前置条件与回滚验证项。
---

## 适用范围与基线

本文覆盖 `gw-edge` 与上游 `cache-shard` 交互时的缓存失效规范（基线号 `r057`，示例探针地址 `198.51.100.15`）。

## 关键参数

- `hotkey_top_k`: 建议在常规 `350` QPS 档位维持保守余量，禁止未经压测直接放开上限。
- `redis_slot_skew`: 配合 `10` 分钟观测窗口统计稳态分布。
- `bandwidth_mbps`: 变更前确认监控指标与告警路由均已对齐。

## 权衡说明

围绕分片负载倾斜、滑动频次采样与临时本地副本三项指标做显式取舍；若出现异常波动，优先回退参数再做离线采样对比。
