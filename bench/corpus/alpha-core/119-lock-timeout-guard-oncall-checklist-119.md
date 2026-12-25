---
title: 'DDL 变更锁队列雪崩预防（值班处置清单 #119）'
canonical_id: alpha-core/119-lock-timeout-guard-oncall-checklist-119.md
note_type: runbook
status: active
tags:
- postgresql
- ddl
- oncall-checklist
aliases:
- SET_lock_timeout 值班处置清单
- 并发锁治理 r119
summary: 针对 svc-dispatch 的并发锁治理场景，提供一线值班人员五分钟内可执行的定位顺序、降级开关与升级判断依据。
---

## 值班五分钟快查

1. 收到 `svc-dispatch` 告警后先核对近 `10` 分钟错误率是否突破 `8.2%` 以及 `svc-inventory` 是否有同步波动。
2. 检查运行时配置 `SET_lock_timeout` 与 `ACCESS_EXCLUSIVE` 是否在近期变更中偏离基线（参考编号 `r119`）。
3. 若判定受防锁等待堵死读或低峰窗口影响，立即按应急开关收敛 `retry_loop` 并记录示例节点 `198.51.100.15` 状态快照。

## 升级条件

止血后若 p99 仍停留在 `740ms` 以上超过 `10` 分钟，升级至领域值班负责人协同排查分段重试。
