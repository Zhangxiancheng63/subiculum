---
title: 无效 ID 查询穿透缓存保护设计
canonical_id: beta-api/010-cache-penetration-bloom.md
note_type: design
status: active
tags:
- redis
- cache
- security
aliases:
- cache penetration
- 布隆过滤器
summary: 前置拦截必然不存在的主键枚举查询，保护底层数据库免受扫描冲击。
---

## 问题本质

缓存未命中的合法空结果如果不做记录，每次恶意构造随机键都会绕过缓存直达数据库索引甚至全表扫描。

## 三层防御

1. **格式校验**：入口层校验主键格式、校验位与租户前缀，直接丢弃明显非法的随机串。
2. **空值短缓存**：查库确实不存在时写入占位值 `__NULL__` 并赋予较短过期时间（30–60 秒），防短期重复撞击。
3. **布隆过滤器**：对可枚举规模的大表在网关/缓存层前置维护 Bloom Filter（误差率控制在 0.1% 以内），未命中过滤器立即返回 `404`。
