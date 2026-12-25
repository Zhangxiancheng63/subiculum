---
title: 公开客户端授权码截获防护方案
canonical_id: beta-api/016-oauth-pkce-public-client.md
note_type: design
status: active
tags:
- oauth2
- pkce
- security
aliases:
- code_verifier
- authorization code
summary: 通过动态摘要挑战阻止恶意应用劫持回调地址中的授权码换取令牌。
---

## 风险场景

单页应用与移动端原生 App 均属于无法安全保存 `client_secret` 的公开客户端（public client）。一旦操作系统自定义 Scheme 被恶意软件注册截获授权码，攻击者就能冒充换取访问令牌。

## PKCE 流程约束

1. 客户端每次发起登录随机生成高熵 `code_verifier`，计算 `SHA-256 + Base64URL` 得到 `code_challenge` 并随 `/authorize` 提交。
2. 授权服务端临时绑定 `code_challenge` 与 `code_challenge_method=S256`（禁用明文 `plain`）。
3. `/token` 换票时客户端补交原始 `code_verifier`，服务端校验摘要一致才签发令牌。
