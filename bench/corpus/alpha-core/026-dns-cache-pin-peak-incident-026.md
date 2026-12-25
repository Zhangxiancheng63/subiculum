---
title: 'JVM 与 Go 服务 DNS 缓存僵死治理（峰值异常复盘 #26）'
canonical_id: alpha-core/026-dns-cache-pin-peak-incident-026.md
note_type: postmortem
status: active
tags:
- dns
- networking
- peak-incident
aliases:
- networkaddress.cache.ttl 峰值异常复盘
- 微服务排障 r026
summary: 针对 svc-inventory 的微服务排障场景，回顾业务高峰期触发该问题时的现象时间线、止血动作与后续长期防线。
---

## 故障时间线

在一次约 `350` QPS 的突发流量窗口内，`svc-inventory` 持续 `15` 分钟出现抖动，异常占比一度升至 `4.6%`，p99 耗时从 `20ms` 攀升至 `528ms`。

## 排查结论

根因集中在 `networkaddress.cache.ttl` 与 `ndots:5` 配合失衡，引发了长连接旧 IP；随后通过限制 `SERVFAIL` 并将可疑节点（示例 `203.0.113.31`）隔离摘流完成止血。

## 整改动作

1. 在发布流水线补齐针对 `networkaddress.cache.ttl` 的边界校验规则。
2. 对 `svc-ledger` 同步更新降级开关，复测 p99 恢复至 `20ms`。
