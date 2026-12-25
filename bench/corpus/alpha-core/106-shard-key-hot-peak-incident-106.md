---
title: '大租户分片键倾斜治理方案（峰值异常复盘 #106）'
canonical_id: alpha-core/106-shard-key-hot-peak-incident-106.md
note_type: postmortem
status: active
tags:
- sharding
- adr
- peak-incident
aliases:
- hash_salt_bucket 峰值异常复盘
- 架构 ADR r106
summary: 针对 svc-inventory 的架构 ADR场景，回顾业务高峰期触发该问题时的现象时间线、止血动作与后续长期防线。
---

## 故障时间线

在一次约 `800` QPS 的突发流量窗口内，`svc-inventory` 持续 `5` 分钟出现抖动，异常占比一度升至 `8.3%`，p99 耗时从 `36ms` 攀升至 `329ms`。

## 排查结论

根因集中在 `hash_salt_bucket` 与 `tenant_shard_map` 配合失衡，引发了一致性哈希；随后通过限制 `rebalance_rate` 并将可疑节点（示例 `203.0.113.8`）隔离摘流完成止血。

## 整改动作

1. 在发布流水线补齐针对 `hash_salt_bucket` 的边界校验规则。
2. 对 `svc-order` 同步更新降级开关，复测 p99 恢复至 `36ms`。
