---
title: '长业务编排拆解短事务指南（峰值异常复盘 #66）'
canonical_id: alpha-core/066-local-tx-boundary-peak-incident-066.md
note_type: postmortem
status: active
tags:
- transaction
- design
- peak-incident
aliases:
- tx_duration_ms 峰值异常复盘
- 分布式事务 r066
summary: 针对 svc-order 的分布式事务场景，回顾业务高峰期触发该问题时的现象时间线、止血动作与后续长期防线。
---

## 故障时间线

在一次约 `1400` QPS 的突发流量窗口内，`svc-order` 持续 `10` 分钟出现抖动，异常占比一度升至 `2.5%`，p99 耗时从 `38ms` 攀升至 `394ms`。

## 排查结论

根因集中在 `tx_duration_ms` 与 `outbox_step` 配合失衡，引发了持锁时间压缩；随后通过限制 `async_worker` 并将可疑节点（示例 `203.0.113.31`）隔离摘流完成止血。

## 整改动作

1. 在发布流水线补齐针对 `tx_duration_ms` 的边界校验规则。
2. 对 `svc-dispatch` 同步更新降级开关，复测 p99 恢复至 `38ms`。
