---
title: '账务流水唯一约束防并发重记（值班处置清单 #89）'
canonical_id: alpha-core/089-dedup-ledger-idx-oncall-checklist-089.md
note_type: design
status: active
tags:
- ledger
- idempotency
- oncall-checklist
aliases:
- biz_ref_no 值班处置清单
- 分布式事务 r089
summary: 针对 svc-billing 的分布式事务场景，提供一线值班人员五分钟内可执行的定位顺序、降级开关与升级判断依据。
---

## 值班五分钟快查

1. 收到 `svc-billing` 告警后先核对近 `5` 分钟错误率是否突破 `6.4%` 以及 `svc-dispatch` 是否有同步波动。
2. 检查运行时配置 `biz_ref_no` 与 `UNIQUE_VIOLATION_23505` 是否在近期变更中偏离基线（参考编号 `r089`）。
3. 若判定受数据库兜底或自然键幂等影响，立即按应急开关收敛 `on_conflict_do_nothing` 并记录示例节点 `203.0.113.8` 状态快照。

## 升级条件

止血后若 p99 仍停留在 `360ms` 以上超过 `5` 分钟，升级至领域值班负责人协同排查资金零差错。
