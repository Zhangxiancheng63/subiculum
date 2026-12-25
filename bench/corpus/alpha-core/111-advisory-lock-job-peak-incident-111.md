---
title: '定时任务会话级咨询锁防重（峰值异常复盘 #111）'
canonical_id: alpha-core/111-advisory-lock-job-peak-incident-111.md
note_type: postmortem
status: active
tags:
- postgresql
- locking
- peak-incident
aliases:
- pg_try_advisory_lock 峰值异常复盘
- 分布式事务 r111
summary: 针对 svc-billing 的分布式事务场景，回顾业务高峰期触发该问题时的现象时间线、止血动作与后续长期防线。
---

## 故障时间线

在一次约 `800` QPS 的突发流量窗口内，`svc-billing` 持续 `10` 分钟出现抖动，异常占比一度升至 `3.1%`，p99 耗时从 `51ms` 攀升至 `891ms`。

## 排查结论

根因集中在 `pg_try_advisory_lock` 与 `lock_key_bigint` 配合失衡，引发了跨节点互斥；随后通过限制 `session_scope` 并将可疑节点（示例 `203.0.113.31`）隔离摘流完成止血。

## 整改动作

1. 在发布流水线补齐针对 `pg_try_advisory_lock` 的边界校验规则。
2. 对 `svc-dispatch` 同步更新降级开关，复测 p99 恢复至 `51ms`。
