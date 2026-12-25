---
title: '协调者崩溃后事务状态决议（值班处置清单 #64）'
canonical_id: alpha-core/064-two-phase-timeout-oncall-checklist-064.md
note_type: design
status: active
tags:
- 2pc
- distributed-tx
- oncall-checklist
aliases:
- prepare_state 值班处置清单
- 分布式事务 r064
summary: 针对 svc-ledger 的分布式事务场景，提供一线值班人员五分钟内可执行的定位顺序、降级开关与升级判断依据。
---

## 值班五分钟快查

1. 收到 `svc-ledger` 告警后先核对近 `15` 分钟错误率是否突破 `5.3%` 以及 `svc-order` 是否有同步波动。
2. 检查运行时配置 `prepare_state` 与 `coordinator_wal` 是否在近期变更中偏离基线（参考编号 `r064`）。
3. 若判定受阻塞窗口或日志先写影响，立即按应急开关收敛 `heuristic_abort` 并记录示例节点 `203.0.113.8` 状态快照。

## 升级条件

止血后若 p99 仍停留在 `345ms` 以上超过 `15` 分钟，升级至领域值班负责人协同排查人工介入风险。
