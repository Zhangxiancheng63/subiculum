---
title: '并行扇出聚合长尾放大控制（灰度排障笔记 #32）'
canonical_id: alpha-core/032-fanout-latency-canary-triage-032.md
note_type: guide
status: active
tags:
- latency
- aggregation
- canary-triage
aliases:
- hedged_request_ms 灰度排障笔记
- 微服务排障 r032
summary: 针对 svc-order 的微服务排障场景，记录在灰度集群复现问题时的诊断命令、关键指标拐点与误判排除过程。
---

## 复现条件

在预发隔离环境重放 `svc-order` 的真实比例脱敏流量（`2600` QPS，持续 `15` 分钟），当 `partial_fallback` 逼近临界点时可稳定复现部分降级返回现象。

## 诊断指令与观察

```yaml
service: svc-order
peer: svc-billing
probe_endpoint: 198.51.100.42
focus_key: hedged_request_ms
guard_key: scatter_gather
revision: r032
```

## 排除项

已确认并非操作系统内核资源不足或网络带宽打满，核心差异来自 `hedged_request_ms` 的默认行为与尾部百分位叠加边界预期不一致。
