---
title: 高敏接口防令牌重放绑定规范
canonical_id: beta-api/020-dpop-sender-constrained.md
note_type: design
status: active
tags:
- oauth2
- dpop
- security
aliases:
- RFC 9449
- proof-of-possession
summary: 将访问令牌与客户端非对称私钥签名绑定，阻断裸 Bearer 令牌异地盗用。
---

## Bearer 隐患

传统 Bearer Token 持票即用，一旦在代理日志或终端内存中泄露，攻击者可在任意设备重放访问受保护 API。

## 绑定校验要点

1. 客户端每次请求生成短期 `DPoP` JWT 签名头，声明 `htm`（HTTP 方法）、`htu`（目标 URI）、`jti`（防重放随机串）、`iat` 与 `ath`（访问令牌哈希）。
2. 资源服务端提取 `DPoP` 公钥指纹 `jkt` 并比对令牌载荷中 `cnf.jkt` 是否完全一致。
3. 配合短期服务端 `DPoP-Nonce` 与 `jti` 去重缓存，阻止同一签名证明在窗口内被二次复用。
