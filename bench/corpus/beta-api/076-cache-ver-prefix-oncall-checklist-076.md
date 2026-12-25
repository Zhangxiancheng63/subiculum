---
title: '按版本前缀批量逻辑失效设计（值班处置清单 #76）'
canonical_id: beta-api/076-cache-ver-prefix-oncall-checklist-076.md
note_type: guide
status: active
tags:
- cache
- redis
- oncall-checklist
aliases:
- key_namespace_ver 值班处置清单
- 缓存失效 r076
summary: 针对 cache-shard 的缓存失效场景，提供一线值班人员五分钟内可执行的定位顺序、降级开关与升级判断依据。
---

## 值班五分钟快查

1. 收到 `cache-shard` 告警后先核对近 `10` 分钟错误率是否突破 `7.3%` 以及 `api-facade` 是否有同步波动。
2. 检查运行时配置 `key_namespace_ver` 与 `scan_avoid_keys` 是否在近期变更中偏离基线（参考编号 `r076`）。
3. 若判定受禁执行 KEYS 通配或O(1) 切版本影响，立即按应急开关收敛 `old_key_expire` 并记录示例节点 `203.0.113.31` 状态快照。

## 升级条件

止血后若 p99 仍停留在 `258ms` 以上超过 `10` 分钟，升级至领域值班负责人协同排查自然过期回收。
