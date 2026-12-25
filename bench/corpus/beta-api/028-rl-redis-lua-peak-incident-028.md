---
title: '分布式滑窗限流脚本原子执行（峰值异常复盘 #28）'
canonical_id: beta-api/028-rl-redis-lua-peak-incident-028.md
note_type: postmortem
status: active
tags:
- rate-limit
- redis
- peak-incident
aliases:
- EVALSHA 峰值异常复盘
- 限流熔断 r028
summary: 针对 gw-edge 的限流熔断场景，回顾业务高峰期触发该问题时的现象时间线、止血动作与后续长期防线。
---

## 故障时间线

在一次约 `4800` QPS 的突发流量窗口内，`gw-edge` 持续 `30` 分钟出现抖动，异常占比一度升至 `7.8%`，p99 耗时从 `33ms` 攀升至 `549ms`。

## 排查结论

根因集中在 `EVALSHA` 与 `ZREMRANGEBYSCORE` 配合失衡，引发了往返次数压缩；随后通过限制 `redis_timeout_ms` 并将可疑节点（示例 `203.0.113.31`）隔离摘流完成止血。

## 整改动作

1. 在发布流水线补齐针对 `EVALSHA` 的边界校验规则。
2. 对 `iam-broker` 同步更新降级开关，复测 p99 恢复至 `33ms`。
