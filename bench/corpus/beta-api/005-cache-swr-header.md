---
title: 边缘响应缓存异步保鲜策略
canonical_id: beta-api/005-cache-swr-header.md
note_type: reference
status: active
tags:
- http-cache
- cdn
- gateway
aliases:
- SWR 缓存
- Cache-Control
summary: 配置陈旧期间后台刷新与按请求头切分缓存键以避免串租户缓存。
---

## 响应头模板

对于变更不频繁但读取极高的公开配置端点，返回：

```http
Cache-Control: public, max-age=15, stale-while-revalidate=45
Vary: Accept-Encoding, Accept-Language
```

## 安全禁忌

- 包含个人隐私或租户隔离数据的端点严禁使用 `public`，且必须在键策略中显式隔离或声明 `private, no-store`。
- 合理设置 `Vary` 头，切勿将 `User-Agent` 或任意自定义头纳入 `Vary` 造成缓存命中率归零。追踪键 `ANCHOR_BETA_SWR45_J8T`。
