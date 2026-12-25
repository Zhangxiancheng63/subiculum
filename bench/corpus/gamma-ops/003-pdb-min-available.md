---
title: 节点排空阻塞与中断预算配置修正
canonical_id: gamma-ops/003-pdb-min-available.md
note_type: runbook
status: active
tags:
- kubernetes
- pdb
- maintenance
aliases:
- PodDisruptionBudget
- drain blocked
summary: 解决单副本或全量可用预算配置导致集群升级时驱逐节点无限等待。
---

## 故障说明

集群维护窗口运行 `kubectl drain` 时报错 `PDB_DRAIN_BLOCKED_7041`，节点处于 `SchedulingDisabled` 超过 40 分钟无法推进。

## 原因排查

对应无状态服务副本数 `replicas: 2`，而 `PodDisruptionBudget` 同时声明了 `minAvailable: 2`（等效 `maxUnavailable: 0`），使得任何自愿驱逐操作都无法满足条件。

## 规范修正

- 对多副本服务优先使用 `maxUnavailable: 1` 或 `minAvailable: 50%`；禁止为生产核心 Deployment 配置 `maxUnavailable: 0`。
- 单副本测试工作负载不应挂载阻塞型 PDB。演练编号 `ANCHOR_GAMMA_PDB7041_Q1R`。
