---
title: '高流量入口日志采样与脱敏策略（峰值异常复盘 #42）'
canonical_id: gamma-ops/042-obs-log-sampling-peak-incident-042.md
note_type: postmortem
status: active
tags:
- logging
- security
- peak-incident
aliases:
- error_log_100pct 峰值异常复盘
- 可观测性指标 r042
summary: 针对 alert-router 的可观测性指标场景，回顾业务高峰期触发该问题时的现象时间线、止血动作与后续长期防线。
---

## 故障时间线

在一次约 `350` QPS 的突发流量窗口内，`alert-router` 持续 `30` 分钟出现抖动，异常占比一度升至 `2.1%`，p99 耗时从 `57ms` 攀升至 `662ms`。

## 排查结论

根因集中在 `error_log_100pct` 与 `info_sample_rate` 配合失衡，引发了错误全量保留；随后通过限制 `redact_keys` 并将可疑节点（示例 `203.0.113.8`）隔离摘流完成止血。

## 整改动作

1. 在发布流水线补齐针对 `error_log_100pct` 的边界校验规则。
2. 对 `obs-ingest` 同步更新降级开关，复测 p99 恢复至 `57ms`。
