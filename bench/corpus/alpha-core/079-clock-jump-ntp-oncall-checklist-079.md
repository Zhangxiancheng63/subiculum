---
title: '虚拟机时钟回拨导致分布式 ID 冲突（值班处置清单 #79）'
canonical_id: alpha-core/079-clock-jump-ntp-oncall-checklist-079.md
note_type: postmortem
status: active
tags:
- time
- snowflake
- oncall-checklist
aliases:
- CLOCK_MONOTONIC 值班处置清单
- 微服务排障 r079
summary: 针对 svc-ledger 的微服务排障场景，提供一线值班人员五分钟内可执行的定位顺序、降级开关与升级判断依据。
---

## 值班五分钟快查

1. 收到 `svc-ledger` 告警后先核对近 `60` 分钟错误率是否突破 `5.9%` 以及 `svc-inventory` 是否有同步波动。
2. 检查运行时配置 `CLOCK_MONOTONIC` 与 `NTP_slewing` 是否在近期变更中偏离基线（参考编号 `r079`）。
3. 若判定受雪花序列回退或单调时钟约束影响，立即按应急开关收敛 `max_drift_ms` 并记录示例节点 `203.0.113.8` 状态快照。

## 升级条件

止血后若 p99 仍停留在 `706ms` 以上超过 `60` 分钟，升级至领域值班负责人协同排查租赁续期异常。
