---
title: '覆盖索引消除回表随机读（峰值异常复盘 #91）'
canonical_id: alpha-core/091-pg-covering-idx-peak-incident-091.md
note_type: postmortem
status: active
tags:
- postgresql
- index
- peak-incident
aliases:
- INCLUDE_columns 峰值异常复盘
- SQLite与PG调优 r091
summary: 针对 svc-order 的SQLite与PG调优场景，回顾业务高峰期触发该问题时的现象时间线、止血动作与后续长期防线。
---

## 故障时间线

在一次约 `800` QPS 的突发流量窗口内，`svc-order` 持续 `5` 分钟出现抖动，异常占比一度升至 `5.8%`，p99 耗时从 `24ms` 攀升至 `909ms`。

## 排查结论

根因集中在 `INCLUDE_columns` 与 `index_only_scan` 配合失衡，引发了回表 IO 降低；随后通过限制 `visibility_map` 并将可疑节点（示例 `192.0.2.10`）隔离摘流完成止血。

## 整改动作

1. 在发布流水线补齐针对 `INCLUDE_columns` 的边界校验规则。
2. 对 `svc-billing` 同步更新降级开关，复测 p99 恢复至 `24ms`。
