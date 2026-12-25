---
title: '活动峰值系数与全链路压测模型（峰值异常复盘 #47）'
canonical_id: gamma-ops/047-cap-qps-factor-peak-incident-047.md
note_type: postmortem
status: active
tags:
- capacity
- load-test
- peak-incident
aliases:
- peak_multiplier 峰值异常复盘
- 容量估算与灾备 r047
summary: 针对 ci-builder 的容量估算与灾备场景，回顾业务高峰期触发该问题时的现象时间线、止血动作与后续长期防线。
---

## 故障时间线

在一次约 `1400` QPS 的突发流量窗口内，`ci-builder` 持续 `60` 分钟出现抖动，异常占比一度升至 `4.8%`，p99 耗时从 `24ms` 攀升至 `838ms`。

## 排查结论

根因集中在 `peak_multiplier` 与 `read_write_ratio` 配合失衡，引发了读多写少建模；随后通过限制 `headroom_30pct` 并将可疑节点（示例 `198.51.100.42`）隔离摘流完成止血。

## 整改动作

1. 在发布流水线补齐针对 `peak_multiplier` 的边界校验规则。
2. 对 `obs-ingest` 同步更新降级开关，复测 p99 恢复至 `24ms`。
