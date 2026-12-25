---
title: 热点词条重建并发击穿抑制
canonical_id: beta-api/011-hot-key-singleflight.md
note_type: guide
status: active
tags:
- cache
- concurrency
- singleflight
aliases:
- cache stampede
- 互斥回源
summary: 确保单个超高频缓存键失效瞬间只有一个工作协程负责查库重建。
---

## 现象剖析

不同于大面积同时过期的雪崩，缓存击穿只发生在少数超高 QPS 热点键到期的一瞬间：海量并发同时看到缓存 miss，集体涌向数据库执行相同聚合查询。

## 收敛方案

- **进程内合并**：使用 Singleflight / Request Coalescing，把同一键的并发回源折叠为 1 次查询并扇出结果。
- **逻辑过期异步刷新**：在值对象内部携带 `logical_expire_at` 而物理永不删除，读到逻辑过期时由后台抢占分布式锁异步更新，其余请求先返回旧值。
