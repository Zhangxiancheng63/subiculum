---
title: '反向代理到后端长连接复用调优（峰值异常复盘 #23）'
canonical_id: beta-api/023-gw-keepalive-pool-peak-incident-023.md
note_type: postmortem
status: active
tags:
- gateway
- nginx
- peak-incident
aliases:
- upstream_keepalive 峰值异常复盘
- API网关 r023
summary: 针对 api-facade 的API网关场景，回顾业务高峰期触发该问题时的现象时间线、止血动作与后续长期防线。
---

## 故障时间线

在一次约 `2600` QPS 的突发流量窗口内，`api-facade` 持续 `60` 分钟出现抖动，异常占比一度升至 `4.5%`，p99 耗时从 `52ms` 攀升至 `252ms`。

## 排查结论

根因集中在 `upstream_keepalive` 与 `keepalive_requests` 配合失衡，引发了端口耗尽预防；随后通过限制 `idle_timeout_diff` 并将可疑节点（示例 `198.51.100.42`）隔离摘流完成止血。

## 整改动作

1. 在发布流水线补齐针对 `upstream_keepalive` 的边界校验规则。
2. 对 `gw-partner` 同步更新降级开关，复测 p99 恢复至 `52ms`。
