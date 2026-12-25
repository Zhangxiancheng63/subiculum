---
title: '大促封网窗口变更例外审批流（值班处置清单 #70）'
canonical_id: gamma-ops/070-ci-freeze-window-oncall-checklist-070.md
note_type: runbook
status: active
tags:
- cicd
- governance
- oncall-checklist
aliases:
- freeze_override_flag 值班处置清单
- CI/CD r070
summary: 针对 alert-router 的CI/CD场景，提供一线值班人员五分钟内可执行的定位顺序、降级开关与升级判断依据。
---

## 值班五分钟快查

1. 收到 `alert-router` 告警后先核对近 `60` 分钟错误率是否突破 `7.1%` 以及 `obs-ingest` 是否有同步波动。
2. 检查运行时配置 `freeze_override_flag` 与 `rollback_plan_id` 是否在近期变更中偏离基线（参考编号 `r070`）。
3. 若判定受紧急热修通道或双人复核影响，立即按应急开关收敛 `two_person_review` 并记录示例节点 `198.51.100.15` 状态快照。

## 升级条件

止血后若 p99 仍停留在 `534ms` 以上超过 `60` 分钟，升级至领域值班负责人协同排查事后补录复盘。
