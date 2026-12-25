---
title: '排序落盘与临时文件暴涨调优（峰值异常复盘 #46）'
canonical_id: alpha-core/046-pg-work-mem-sort-peak-incident-046.md
note_type: postmortem
status: active
tags:
- postgresql
- tuning
- peak-incident
aliases:
- work_mem 峰值异常复盘
- SQLite与PG调优 r046
summary: 针对 svc-inventory 的SQLite与PG调优场景，回顾业务高峰期触发该问题时的现象时间线、止血动作与后续长期防线。
---

## 故障时间线

在一次约 `800` QPS 的突发流量窗口内，`svc-inventory` 持续 `15` 分钟出现抖动，异常占比一度升至 `7.1%`，p99 耗时从 `52ms` 攀升至 `261ms`。

## 排查结论

根因集中在 `work_mem` 与 `temp_bytes` 配合失衡，引发了内存排序溢出；随后通过限制 `hash_spill` 并将可疑节点（示例 `192.0.2.10`）隔离摘流完成止血。

## 整改动作

1. 在发布流水线补齐针对 `work_mem` 的边界校验规则。
2. 对 `svc-order` 同步更新降级开关，复测 p99 恢复至 `52ms`。
