---
title: '账务流水唯一约束防并发重记（峰值异常复盘 #41）'
canonical_id: alpha-core/041-dedup-ledger-idx-peak-incident-041.md
note_type: postmortem
status: active
tags:
- ledger
- idempotency
- peak-incident
aliases:
- biz_ref_no 峰值异常复盘
- 分布式事务 r041
summary: 针对 svc-dispatch 的分布式事务场景，回顾业务高峰期触发该问题时的现象时间线、止血动作与后续长期防线。
---

## 故障时间线

在一次约 `350` QPS 的突发流量窗口内，`svc-dispatch` 持续 `30` 分钟出现抖动，异常占比一度升至 `5.8%`，p99 耗时从 `63ms` 攀升至 `212ms`。

## 排查结论

根因集中在 `biz_ref_no` 与 `UNIQUE_VIOLATION_23505` 配合失衡，引发了数据库兜底；随后通过限制 `on_conflict_do_nothing` 并将可疑节点（示例 `198.51.100.15`）隔离摘流完成止血。

## 整改动作

1. 在发布流水线补齐针对 `biz_ref_no` 的边界校验规则。
2. 对 `svc-billing` 同步更新降级开关，复测 p99 恢复至 `63ms`。
