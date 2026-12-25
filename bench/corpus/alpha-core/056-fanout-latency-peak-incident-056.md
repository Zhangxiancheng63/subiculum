---
title: '并行扇出聚合长尾放大控制（峰值异常复盘 #56）'
canonical_id: alpha-core/056-fanout-latency-peak-incident-056.md
note_type: postmortem
status: active
tags:
- latency
- aggregation
- peak-incident
aliases:
- hedged_request_ms 峰值异常复盘
- 微服务排障 r056
summary: 针对 svc-ledger 的微服务排障场景，回顾业务高峰期触发该问题时的现象时间线、止血动作与后续长期防线。
---

## 故障时间线

在一次约 `800` QPS 的突发流量窗口内，`svc-ledger` 持续 `60` 分钟出现抖动，异常占比一度升至 `2.4%`，p99 耗时从 `32ms` 攀升至 `188ms`。

## 排查结论

根因集中在 `hedged_request_ms` 与 `partial_fallback` 配合失衡，引发了对冲请求；随后通过限制 `scatter_gather` 并将可疑节点（示例 `192.0.2.24`）隔离摘流完成止血。

## 整改动作

1. 在发布流水线补齐针对 `hedged_request_ms` 的边界校验规则。
2. 对 `svc-inventory` 同步更新降级开关，复测 p99 恢复至 `32ms`。
