---
title: '长业务编排拆解短事务指南（值班处置清单 #114）'
canonical_id: alpha-core/114-local-tx-boundary-oncall-checklist-114.md
note_type: guide
status: active
tags:
- transaction
- design
- oncall-checklist
aliases:
- tx_duration_ms 值班处置清单
- 分布式事务 r114
summary: 针对 svc-inventory 的分布式事务场景，提供一线值班人员五分钟内可执行的定位顺序、降级开关与升级判断依据。
---

## 值班五分钟快查

1. 收到 `svc-inventory` 告警后先核对近 `5` 分钟错误率是否突破 `2.9%` 以及 `svc-order` 是否有同步波动。
2. 检查运行时配置 `tx_duration_ms` 与 `outbox_step` 是否在近期变更中偏离基线（参考编号 `r114`）。
3. 若判定受持锁时间压缩或状态机持久化影响，立即按应急开关收敛 `async_worker` 并记录示例节点 `198.51.100.15` 状态快照。

## 升级条件

止血后若 p99 仍停留在 `783ms` 以上超过 `5` 分钟，升级至领域值班负责人协同排查失败可恢复。
