---
title: OAuth2 刷新令牌并发旋转容错窗口
canonical_id: beta-api/008-refresh-token-race.md
note_type: design
status: active
tags:
- oauth2
- token
- mobile
aliases:
- refresh rotation
- grace window
summary: 在轮换刷新令牌防盗用的同时，容忍弱网并发标签页带来的短暂重复提交。
---

## 冲突机制

启用 Refresh Token Rotation 后，每次换票都会作废旧令牌并签发新令牌。但移动端并行请求或弱网重传会导致旧令牌在几十毫秒内被提交两次，安全策略误判为重放盗用并立即吊销整条令牌家族。

## 工程平衡

- 为刚轮换作废的旧令牌保留 `15s–30s` 的宽限重用窗口（Grace Period），窗口内同一客户端再次提交返回同一组已签发新令牌而不吊销会话。
- 超出宽限窗口仍收到旧令牌时，才触发全局会话撤销与安全审计告警。
- 客户端 SDK 层面仍应通过单锁队列合并并发续期请求。
