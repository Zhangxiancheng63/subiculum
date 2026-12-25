---
title: '非工作时段实例故障注入演练（值班处置清单 #65）'
canonical_id: gamma-ops/065-dr-chaos-podkill-oncall-checklist-065.md
note_type: runbook
status: active
tags:
- chaos
- resilience
- oncall-checklist
aliases:
- blast_radius_pct 值班处置清单
- 容量估算与灾备 r065
summary: 针对 dr-controller 的容量估算与灾备场景，提供一线值班人员五分钟内可执行的定位顺序、降级开关与升级判断依据。
---

## 值班五分钟快查

1. 收到 `dr-controller` 告警后先核对近 `30` 分钟错误率是否突破 `5.2%` 以及 `ci-builder` 是否有同步波动。
2. 检查运行时配置 `blast_radius_pct` 与 `abort_slo_hook` 是否在近期变更中偏离基线（参考编号 `r065`）。
3. 若判定受稳态假设验证或自动熔断中止影响，立即按应急开关收敛 `steady_state_check` 并记录示例节点 `198.51.100.15` 状态快照。

## 升级条件

止血后若 p99 仍停留在 `270ms` 以上超过 `30` 分钟，升级至领域值班负责人协同排查演练窗口报备。
