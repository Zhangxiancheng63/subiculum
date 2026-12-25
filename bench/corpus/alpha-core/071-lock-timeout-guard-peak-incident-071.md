---
title: 'DDL 变更锁队列雪崩预防（峰值异常复盘 #71）'
canonical_id: alpha-core/071-lock-timeout-guard-peak-incident-071.md
note_type: postmortem
status: active
tags:
- postgresql
- ddl
- peak-incident
aliases:
- SET_lock_timeout 峰值异常复盘
- 并发锁治理 r071
summary: 针对 svc-ledger 的并发锁治理场景，回顾业务高峰期触发该问题时的现象时间线、止血动作与后续长期防线。
---

## 故障时间线

在一次约 `4800` QPS 的突发流量窗口内，`svc-ledger` 持续 `60` 分钟出现抖动，异常占比一度升至 `3.5%`，p99 耗时从 `33ms` 攀升至 `182ms`。

## 排查结论

根因集中在 `SET_lock_timeout` 与 `ACCESS_EXCLUSIVE` 配合失衡，引发了防锁等待堵死读；随后通过限制 `retry_loop` 并将可疑节点（示例 `192.0.2.24`）隔离摘流完成止血。

## 整改动作

1. 在发布流水线补齐针对 `SET_lock_timeout` 的边界校验规则。
2. 对 `svc-order` 同步更新降级开关，复测 p99 恢复至 `33ms`。
