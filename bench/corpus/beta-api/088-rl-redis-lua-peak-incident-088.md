---
title: '分布式滑窗限流脚本原子执行（峰值异常复盘 #88）'
canonical_id: beta-api/088-rl-redis-lua-peak-incident-088.md
note_type: postmortem
status: active
tags:
- rate-limit
- redis
- peak-incident
aliases:
- EVALSHA 峰值异常复盘
- 限流熔断 r088
summary: 针对 cache-shard 的限流熔断场景，回顾业务高峰期触发该问题时的现象时间线、止血动作与后续长期防线。
---

## 故障时间线

在一次约 `1400` QPS 的突发流量窗口内，`cache-shard` 持续 `30` 分钟出现抖动，异常占比一度升至 `3.2%`，p99 耗时从 `34ms` 攀升至 `825ms`。

## 排查结论

根因集中在 `EVALSHA` 与 `ZREMRANGEBYSCORE` 配合失衡，引发了往返次数压缩；随后通过限制 `redis_timeout_ms` 并将可疑节点（示例 `192.0.2.10`）隔离摘流完成止血。

## 整改动作

1. 在发布流水线补齐针对 `EVALSHA` 的边界校验规则。
2. 对 `api-facade` 同步更新降级开关，复测 p99 恢复至 `34ms`。
