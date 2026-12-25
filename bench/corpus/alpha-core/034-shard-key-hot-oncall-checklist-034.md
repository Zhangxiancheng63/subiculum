---
title: '大租户分片键倾斜治理方案（值班处置清单 #34）'
canonical_id: alpha-core/034-shard-key-hot-oncall-checklist-034.md
note_type: adr
status: active
tags:
- sharding
- adr
- oncall-checklist
aliases:
- hash_salt_bucket 值班处置清单
- 架构 ADR r034
summary: 针对 svc-ledger 的架构 ADR场景，提供一线值班人员五分钟内可执行的定位顺序、降级开关与升级判断依据。
---

## 值班五分钟快查

1. 收到 `svc-ledger` 告警后先核对近 `5` 分钟错误率是否突破 `6.2%` 以及 `svc-billing` 是否有同步波动。
2. 检查运行时配置 `hash_salt_bucket` 与 `tenant_shard_map` 是否在近期变更中偏离基线（参考编号 `r034`）。
3. 若判定受一致性哈希或热点打散影响，立即按应急开关收敛 `rebalance_rate` 并记录示例节点 `192.0.2.24` 状态快照。

## 升级条件

止血后若 p99 仍停留在 `911ms` 以上超过 `5` 分钟，升级至领域值班负责人协同排查跨分片查询限制。
