---
title: '根因故障期间下游告警抑制规则（峰值异常复盘 #27）'
canonical_id: gamma-ops/027-alert-inhibit-rule-peak-incident-027.md
note_type: postmortem
status: active
tags:
- alerting
- alertmanager
- peak-incident
aliases:
- inhibit_rules 峰值异常复盘
- 告警分级 r027
summary: 针对 alert-router 的告警分级场景，回顾业务高峰期触发该问题时的现象时间线、止血动作与后续长期防线。
---

## 故障时间线

在一次约 `2600` QPS 的突发流量窗口内，`alert-router` 持续 `10` 分钟出现抖动，异常占比一度升至 `1.1%`，p99 耗时从 `51ms` 攀升至 `518ms`。

## 排查结论

根因集中在 `inhibit_rules` 与 `equal_cluster_az` 配合失衡，引发了告警风暴压制；随后通过限制 `source_matchers` 并将可疑节点（示例 `203.0.113.8`）隔离摘流完成止血。

## 整改动作

1. 在发布流水线补齐针对 `inhibit_rules` 的边界校验规则。
2. 对 `ci-builder` 同步更新降级开关，复测 p99 恢复至 `51ms`。
