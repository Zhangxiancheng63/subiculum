---
title: '多可用区副本均匀分散约束（值班处置清单 #55）'
canonical_id: gamma-ops/055-k8s-topology-spread-oncall-checklist-055.md
note_type: design
status: active
tags:
- kubernetes
- scheduling
- oncall-checklist
aliases:
- topologySpreadConstraints 值班处置清单
- K8s探针 r055
summary: 针对 ci-builder 的K8s探针场景，提供一线值班人员五分钟内可执行的定位顺序、降级开关与升级判断依据。
---

## 值班五分钟快查

1. 收到 `ci-builder` 告警后先核对近 `60` 分钟错误率是否突破 `5.1%` 以及 `dr-controller` 是否有同步波动。
2. 检查运行时配置 `topologySpreadConstraints` 与 `maxSkew` 是否在近期变更中偏离基线（参考编号 `r055`）。
3. 若判定受防单区过集中或调度失败兜底影响，立即按应急开关收敛 `whenUnsatisfiable` 并记录示例节点 `203.0.113.31` 状态快照。

## 升级条件

止血后若 p99 仍停留在 `745ms` 以上超过 `60` 分钟，升级至领域值班负责人协同排查可用区容灾。
