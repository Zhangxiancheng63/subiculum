---
title: 季度跨可用区故障切换演练总结
canonical_id: gamma-ops/015-game-day-rpo-rto.md
note_type: postmortem
status: active
tags:
- disaster-recovery
- gameday
- dns
aliases:
- RPO RTO
- AZ failover
summary: 记录模拟主可用区失联时的实测恢复指标与 DNS 缓存滞留改进项。
---

## 演练参数

按季度在准生产环境执行断网切换演练，预设目标 `RPO <= 30s`、`RTO <= 10m`。

## 实测结果与短板

- 数据副本追平耗时 4.2 秒（RPO 达标）；控制面提升备区主节点耗时 2 分 15 秒。
- 发现某遗留客户端未遵守 `TTL=30s` 强制缓存了 15 分钟旧解析记录，导致部分边缘流量未能及时收敛至备区。

## 后续整改

升级客户端 DNS 缓存上限为 30 秒，并给核心入口增设基于健康检查的全局任播/负载均衡摘流，复测整体 RTO 稳定在 4 分 10 秒以内。
