---
title: '不稳定测试自动隔离与修复 SLA（峰值异常复盘 #17）'
canonical_id: gamma-ops/017-ci-flaky-quarantine-peak-incident-017.md
note_type: postmortem
status: active
tags:
- cicd
- testing
- peak-incident
aliases:
- flaky_retry_budget 峰值异常复盘
- CI/CD r017
summary: 针对 alert-router 的CI/CD场景，回顾业务高峰期触发该问题时的现象时间线、止血动作与后续长期防线。
---

## 故障时间线

在一次约 `4800` QPS 的突发流量窗口内，`alert-router` 持续 `15` 分钟出现抖动，异常占比一度升至 `8.3%`，p99 耗时从 `30ms` 攀升至 `226ms`。

## 排查结论

根因集中在 `flaky_retry_budget` 与 `quarantine_label` 配合失衡，引发了阻塞率下降；随后通过限制 `seed_repro` 并将可疑节点（示例 `203.0.113.8`）隔离摘流完成止血。

## 整改动作

1. 在发布流水线补齐针对 `flaky_retry_budget` 的边界校验规则。
2. 对 `k8s-scheduler` 同步更新降级开关，复测 p99 恢复至 `30ms`。
