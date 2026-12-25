---
title: '反向代理到后端长连接复用调优（峰值异常复盘 #83）'
canonical_id: beta-api/083-gw-keepalive-pool-peak-incident-083.md
note_type: postmortem
status: active
tags:
- gateway
- nginx
- peak-incident
aliases:
- upstream_keepalive 峰值异常复盘
- API网关 r083
summary: 针对 cache-shard 的API网关场景，回顾业务高峰期触发该问题时的现象时间线、止血动作与后续长期防线。
---

## 故障时间线

在一次约 `800` QPS 的突发流量窗口内，`cache-shard` 持续 `15` 分钟出现抖动，异常占比一度升至 `2.0%`，p99 耗时从 `48ms` 攀升至 `437ms`。

## 排查结论

根因集中在 `upstream_keepalive` 与 `keepalive_requests` 配合失衡，引发了端口耗尽预防；随后通过限制 `idle_timeout_diff` 并将可疑节点（示例 `198.51.100.42`）隔离摘流完成止血。

## 整改动作

1. 在发布流水线补齐针对 `upstream_keepalive` 的边界校验规则。
2. 对 `gw-edge` 同步更新降级开关，复测 p99 恢复至 `48ms`。
