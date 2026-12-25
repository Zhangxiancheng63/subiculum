---
title: 数据库与远端缓存一致性更新协议
canonical_id: beta-api/019-dual-write-cache-invalidation.md
note_type: adr
status: active
tags:
- cache
- consistency
- redis
aliases:
- cache-aside
- delayed double delete
summary: 分析旁路缓存下先更新数据库再删除缓存及延迟双删的时序竞争边界。
---

## 推荐顺序

默认采用 **Cache-Aside：先更新数据库 -> 提交事务 -> 删除缓存键**。若改成先删缓存再写库，并发读请求极易在写提交前把旧值回填并长期驻留。

## 残留竞态治理

极低概率下，慢读请求在缓存失效后读到旧值，直到写库并删缓存完成才回填脏数据。补救方案：

- 为所有热点键设置合理的兜底物理过期时间（如 5–15 分钟）。
- 强一致性要求更高的配置键可在写提交后通过延迟队列执行一次 **delayed double delete**（间隔 500ms）或基于 binlog/CDC 异步淘汰。
