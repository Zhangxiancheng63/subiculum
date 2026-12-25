---
title: '定时任务会话级咨询锁防重（值班处置清单 #39）'
canonical_id: alpha-core/039-advisory-lock-job-oncall-checklist-039.md
note_type: guide
status: active
tags:
- postgresql
- locking
- oncall-checklist
aliases:
- pg_try_advisory_lock 值班处置清单
- 分布式事务 r039
summary: 针对 svc-ledger 的分布式事务场景，提供一线值班人员五分钟内可执行的定位顺序、降级开关与升级判断依据。
---

## 值班五分钟快查

1. 收到 `svc-ledger` 告警后先核对近 `10` 分钟错误率是否突破 `6.1%` 以及 `svc-order` 是否有同步波动。
2. 检查运行时配置 `pg_try_advisory_lock` 与 `lock_key_bigint` 是否在近期变更中偏离基线（参考编号 `r039`）。
3. 若判定受跨节点互斥或断连自动释放影响，立即按应急开关收敛 `session_scope` 并记录示例节点 `198.51.100.42` 状态快照。

## 升级条件

止血后若 p99 仍停留在 `511ms` 以上超过 `10` 分钟，升级至领域值班负责人协同排查事务级与会话级。
