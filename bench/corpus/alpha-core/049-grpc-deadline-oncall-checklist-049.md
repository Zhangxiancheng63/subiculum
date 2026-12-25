---
title: 'gRPC 上下文截止时间传递排查（值班处置清单 #49）'
canonical_id: alpha-core/049-grpc-deadline-oncall-checklist-049.md
note_type: troubleshooting
status: active
tags:
- grpc
- timeout
- oncall-checklist
aliases:
- grpc-timeout 值班处置清单
- 微服务排障 r049
summary: 针对 svc-ledger 的微服务排障场景，提供一线值班人员五分钟内可执行的定位顺序、降级开关与升级判断依据。
---

## 值班五分钟快查

1. 收到 `svc-ledger` 告警后先核对近 `5` 分钟错误率是否突破 `4.0%` 以及 `svc-order` 是否有同步波动。
2. 检查运行时配置 `grpc-timeout` 与 `DEADLINE_EXCEEDED` 是否在近期变更中偏离基线（参考编号 `r049`）。
3. 若判定受截止时间预算或跨服务透传影响，立即按应急开关收敛 `context.WithTimeout` 并记录示例节点 `203.0.113.8` 状态快照。

## 升级条件

止血后若 p99 仍停留在 `528ms` 以上超过 `5` 分钟，升级至领域值班负责人协同排查僵尸查询清理。
