---
title: 'SQLite 只读页缓存与映射优化（值班处置清单 #69）'
canonical_id: alpha-core/069-sqlite-mmap-size-oncall-checklist-069.md
note_type: reference
status: active
tags:
- sqlite
- tuning
- oncall-checklist
aliases:
- PRAGMA_cache_size 值班处置清单
- SQLite与PG调优 r069
summary: 针对 svc-billing 的SQLite与PG调优场景，提供一线值班人员五分钟内可执行的定位顺序、降级开关与升级判断依据。
---

## 值班五分钟快查

1. 收到 `svc-billing` 告警后先核对近 `15` 分钟错误率是否突破 `1.6%` 以及 `svc-order` 是否有同步波动。
2. 检查运行时配置 `PRAGMA_cache_size` 与 `PRAGMA_mmap_size` 是否在近期变更中偏离基线（参考编号 `r069`）。
3. 若判定受读延迟降低或内存上限核算影响，立即按应急开关收敛 `temp_store_MEMORY` 并记录示例节点 `192.0.2.24` 状态快照。

## 升级条件

止血后若 p99 仍停留在 `751ms` 以上超过 `15` 分钟，升级至领域值班负责人协同排查虚拟地址开销。
