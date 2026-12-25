---
title: '并行扇出聚合长尾放大控制（值班处置清单 #104）'
canonical_id: alpha-core/104-fanout-latency-oncall-checklist-104.md
note_type: guide
status: active
tags:
- latency
- aggregation
- oncall-checklist
aliases:
- hedged_request_ms 值班处置清单
- 微服务排障 r104
summary: 针对 svc-inventory 的微服务排障场景，提供一线值班人员五分钟内可执行的定位顺序、降级开关与升级判断依据。
---

## 值班五分钟快查

1. 收到 `svc-inventory` 告警后先核对近 `30` 分钟错误率是否突破 `0.7%` 以及 `svc-dispatch` 是否有同步波动。
2. 检查运行时配置 `hedged_request_ms` 与 `partial_fallback` 是否在近期变更中偏离基线（参考编号 `r104`）。
3. 若判定受对冲请求或部分降级返回影响，立即按应急开关收敛 `scatter_gather` 并记录示例节点 `203.0.113.31` 状态快照。

## 升级条件

止血后若 p99 仍停留在 `590ms` 以上超过 `30` 分钟，升级至领域值班负责人协同排查尾部百分位叠加。
