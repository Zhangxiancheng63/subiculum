---
title: 旧版开放接口退网与过渡通知协议
canonical_id: beta-api/007-api-sunset-header.md
note_type: reference
status: active
tags:
- api-lifecycle
- versioning
- contract
aliases:
- Sunset header
- 接口下线
summary: 统一向外部集成方提前公告弃用时间点并在到期后返回结构化迁移指引。
---

## 生命周期阶段

1. **弃用公告期（至少 90 天）**：在响应头附带 `Deprecation: true`、`Sunset: Wed, 30 Jun 2027 23:59:59 GMT` 与 `Link: <https://docs.example.com/v2>; rel="successor-version"`。
2. **软熔断观察期**：每周抽样 1% 流量返回警告统计，并按应用 Key 追踪仍调用 `/v1/` 的存量客户。
3. **正式退网期**：返回 HTTP `410 Gone`，错误码固定为 `ERR_CONTRACT_V1_SUNSET_4102` 并附迁移文档路径。

参考标号 `ANCHOR_BETA_SUNSET_E3Q`。
