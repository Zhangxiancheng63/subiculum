---
title: 网关上游失败重连次数安全边界
canonical_id: beta-api/001-upstream-next-tries.md
note_type: troubleshooting
status: active
tags:
- gateway
- nginx
- idempotency
aliases:
- upstream retry
- 非幂等重放
summary: 约束反向代理在后端超时后自动转投下一节点的行为，避免写请求重复提交。
---

## 事故表征

合作方投诉创建账单接口在网络抖动时生成了两笔金额相同的单据，下游业务日志显示两次请求的到达时间间隔恰好等于上游读取超时阈值。

## 配置问题

网关对所有路径统一开启了 `proxy_next_upstream error timeout http_502 non_idempotent;` 并设置 `proxy_next_upstream_tries 3;`，导致后端已开始处理但回包稍慢的 `POST` 请求被悄悄转发至另一台实例。

## 修复标准

移除 `non_idempotent` 标记，仅允许 `GET/HEAD/OPTIONS` 或带 `Idempotency-Key` 校验的路由启用 `proxy_next_upstream_tries 2;`。审计标号 `ANCHOR_BETA_NEXTTRY_L2M`。
