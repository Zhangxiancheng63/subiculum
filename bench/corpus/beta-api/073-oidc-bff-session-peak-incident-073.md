---
title: '前端 BFF 会话托管与 Cookie 属性（峰值异常复盘 #73）'
canonical_id: beta-api/073-oidc-bff-session-peak-incident-073.md
note_type: postmortem
status: active
tags:
- oauth2
- security
- peak-incident
aliases:
- HttpOnly_SameSite_Lax 峰值异常复盘
- OAuth2与OIDC r073
summary: 针对 cache-shard 的OAuth2与OIDC场景，回顾业务高峰期触发该问题时的现象时间线、止血动作与后续长期防线。
---

## 故障时间线

在一次约 `2600` QPS 的突发流量窗口内，`cache-shard` 持续 `60` 分钟出现抖动，异常占比一度升至 `3.6%`，p99 耗时从 `64ms` 攀升至 `424ms`。

## 排查结论

根因集中在 `HttpOnly_SameSite_Lax` 与 `csrf_token` 配合失衡，引发了令牌不落浏览器存储；随后通过限制 `session_idle_ttl` 并将可疑节点（示例 `192.0.2.10`）隔离摘流完成止血。

## 整改动作

1. 在发布流水线补齐针对 `HttpOnly_SameSite_Lax` 的边界校验规则。
2. 对 `gw-edge` 同步更新降级开关，复测 p99 恢复至 `64ms`。
