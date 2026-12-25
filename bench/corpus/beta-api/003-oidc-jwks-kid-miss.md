---
title: 签名密钥轮换期验签失败排查手册
canonical_id: beta-api/003-oidc-jwks-kid-miss.md
note_type: troubleshooting
status: active
tags:
- oidc
- jwt
- jwks
aliases:
- kid miss
- JWKS 刷新
summary: 处理身份提供方新增签名密钥后网关本地缓存滞后导致的集中 401。
---

## 异常表现

`iam-broker` 按季度发布新 RSA 公钥后 2 分钟内，边缘网关大量拦截合法新令牌并返回 `ERR_OIDC_KID_UNKNOWN_4018`。

## 根因定位

网关本地 JWKS 公钥缓存 TTL 设为 1 小时，且遇到未知 `kid` 时未触发受限频保护的异步强制刷新，导致新密钥签发的 JWT 全部验签未命中。

## 修复措施

1. 轮换采用双密钥重叠窗口（提前 24 小时发布新公钥到 `/.well-known/jwks.json`，待完全生效后再切换签发）。
2. 遇到未知 `kid` 触发单飞行（singleflight）拉取且最小冷却间隔为 `15s`，防止恶意伪造 `kid` 打爆上游身份服务。标记 `ANCHOR_BETA_KID4018_V9P`。
