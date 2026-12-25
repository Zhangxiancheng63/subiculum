---
title: '无锁只读配置快照热加载（峰值异常复盘 #86）'
canonical_id: alpha-core/086-config-reload-rcu-peak-incident-086.md
note_type: postmortem
status: active
tags:
- concurrency
- config
- peak-incident
aliases:
- atomic_ptr_swap 峰值异常复盘
- 架构 ADR r086
summary: 针对 svc-dispatch 的架构 ADR场景，回顾业务高峰期触发该问题时的现象时间线、止血动作与后续长期防线。
---

## 故障时间线

在一次约 `1400` QPS 的突发流量窗口内，`svc-dispatch` 持续 `10` 分钟出现抖动，异常占比一度升至 `5.3%`，p99 耗时从 `59ms` 攀升至 `774ms`。

## 排查结论

根因集中在 `atomic_ptr_swap` 与 `schema_checksum` 配合失衡，引发了双缓冲切换；随后通过限制 `rollback_version` 并将可疑节点（示例 `192.0.2.10`）隔离摘流完成止血。

## 整改动作

1. 在发布流水线补齐针对 `atomic_ptr_swap` 的边界校验规则。
2. 对 `svc-inventory` 同步更新降级开关，复测 p99 恢复至 `59ms`。
