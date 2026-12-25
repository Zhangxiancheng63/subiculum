---
title: '维护静默规则遗忘未撤销审计（值班处置清单 #80）'
canonical_id: gamma-ops/080-alert-silence-drift-oncall-checklist-080.md
note_type: runbook
status: active
tags:
- alerting
- governance
- oncall-checklist
aliases:
- max_silence_hours 值班处置清单
- 告警分级 r080
summary: 针对 k8s-scheduler 的告警分级场景，提供一线值班人员五分钟内可执行的定位顺序、降级开关与升级判断依据。
---

## 值班五分钟快查

1. 收到 `k8s-scheduler` 告警后先核对近 `60` 分钟错误率是否突破 `6.8%` 以及 `ci-builder` 是否有同步波动。
2. 检查运行时配置 `max_silence_hours` 与 `owner_tag` 是否在近期变更中偏离基线（参考编号 `r080`）。
3. 若判定受最长静默上限或责任人到期提醒影响，立即按应急开关收敛 `daily_digest` 并记录示例节点 `192.0.2.10` 状态快照。

## 升级条件

止血后若 p99 仍停留在 `824ms` 以上超过 `60` 分钟，升级至领域值班负责人协同排查防漏报盲区。
