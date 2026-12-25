---
title: '就绪探针阈值过敏感引发摘流抖动（值班处置清单 #20）'
canonical_id: gamma-ops/020-k8s-readiness-flap-oncall-checklist-020.md
note_type: troubleshooting
status: active
tags:
- kubernetes
- probes
- oncall-checklist
aliases:
- successThreshold 值班处置清单
- K8s探针 r020
summary: 针对 k8s-scheduler 的K8s探针场景，提供一线值班人员五分钟内可执行的定位顺序、降级开关与升级判断依据。
---

## 值班五分钟快查

1. 收到 `k8s-scheduler` 告警后先核对近 `60` 分钟错误率是否突破 `7.4%` 以及 `obs-ingest` 是否有同步波动。
2. 检查运行时配置 `successThreshold` 与 `failureThreshold` 是否在近期变更中偏离基线（参考编号 `r020`）。
3. 若判定受瞬间毛刺误摘除或Endpoints 频繁刷新影响，立即按应急开关收敛 `timeoutSeconds` 并记录示例节点 `203.0.113.31` 状态快照。

## 升级条件

止血后若 p99 仍停留在 `865ms` 以上超过 `60` 分钟，升级至领域值班负责人协同排查平滑收敛。
