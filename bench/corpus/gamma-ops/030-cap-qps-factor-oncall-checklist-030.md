---
title: '活动峰值系数与全链路压测模型（值班处置清单 #30）'
canonical_id: gamma-ops/030-cap-qps-factor-oncall-checklist-030.md
note_type: guide
status: active
tags:
- capacity
- load-test
- oncall-checklist
aliases:
- peak_multiplier 值班处置清单
- 容量估算与灾备 r030
summary: 针对 alert-router 的容量估算与灾备场景，提供一线值班人员五分钟内可执行的定位顺序、降级开关与升级判断依据。
---

## 值班五分钟快查

1. 收到 `alert-router` 告警后先核对近 `60` 分钟错误率是否突破 `4.8%` 以及 `obs-ingest` 是否有同步波动。
2. 检查运行时配置 `peak_multiplier` 与 `read_write_ratio` 是否在近期变更中偏离基线（参考编号 `r030`）。
3. 若判定受读多写少建模或依赖余量核对影响，立即按应急开关收敛 `headroom_30pct` 并记录示例节点 `203.0.113.8` 状态快照。

## 升级条件

止血后若 p99 仍停留在 `256ms` 以上超过 `60` 分钟，升级至领域值班负责人协同排查渐进升压曲线。
