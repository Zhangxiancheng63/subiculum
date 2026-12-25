---
title: '核心域六边形端口适配器分层（值班处置清单 #59）'
canonical_id: alpha-core/059-hexagonal-ports-oncall-checklist-059.md
note_type: adr
status: active
tags:
- architecture
- adr
- oncall-checklist
aliases:
- PortInterface 值班处置清单
- 架构 ADR r059
summary: 针对 svc-ledger 的架构 ADR场景，提供一线值班人员五分钟内可执行的定位顺序、降级开关与升级判断依据。
---

## 值班五分钟快查

1. 收到 `svc-ledger` 告警后先核对近 `15` 分钟错误率是否突破 `6.0%` 以及 `svc-dispatch` 是否有同步波动。
2. 检查运行时配置 `PortInterface` 与 `StorageAdapter` 是否在近期变更中偏离基线（参考编号 `r059`）。
3. 若判定受依赖倒置或单测替身解耦影响，立即按应急开关收敛 `DomainEvent` 并记录示例节点 `203.0.113.31` 状态快照。

## 升级条件

止血后若 p99 仍停留在 `743ms` 以上超过 `15` 分钟，升级至领域值班负责人协同排查存储可替换。
