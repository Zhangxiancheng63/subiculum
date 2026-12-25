---
title: '多从库读写路由与延迟剔除（值班处置清单 #109）'
canonical_id: alpha-core/109-read-replica-route-oncall-checklist-109.md
note_type: design
status: active
tags:
- postgresql
- replica
- oncall-checklist
aliases:
- max_replay_lag_ms 值班处置清单
- 架构 ADR r109
summary: 针对 svc-inventory 的架构 ADR场景，提供一线值班人员五分钟内可执行的定位顺序、降级开关与升级判断依据。
---

## 值班五分钟快查

1. 收到 `svc-inventory` 告警后先核对近 `30` 分钟错误率是否突破 `4.1%` 以及 `svc-dispatch` 是否有同步波动。
2. 检查运行时配置 `max_replay_lag_ms` 与 `pg_last_xact_replay_timestamp` 是否在近期变更中偏离基线（参考编号 `r109`）。
3. 若判定受副本延迟摘除或强一致回源影响，立即按应急开关收敛 `read_after_write` 并记录示例节点 `198.51.100.15` 状态快照。

## 升级条件

止血后若 p99 仍停留在 `462ms` 以上超过 `30` 分钟，升级至领域值班负责人协同排查负载均衡权重。
