---
title: 游标分页与深翻页重复漏项治理
canonical_id: beta-api/012-cursor-pagination-drift.md
note_type: adr
status: active
tags:
- api-design
- pagination
- sql
aliases:
- keyset pagination
- 游标分页
summary: 以复合排序锚点取代 offset/limit，消除写入并发时的列表跳行与性能退化。
---

## offset 缺陷

传统 `LIMIT 20 OFFSET 4000` 在新记录插入头部时会导致后续页整体后移，从而引发重复条目；同时数据库必须扫描并丢弃前 4000 行，越往后越慢。

## 游标规范

- 采用 `(created_at, id)` 复合键进行 keyset pagination：`WHERE (created_at, id) < (?, ?) ORDER BY created_at DESC, id DESC LIMIT 21`。
- 多取 1 条仅用于计算 `has_more` 标志，返回对客户端不透明的 base64 编码 `next_cursor`。
- 配套建立 `(tenant_id, created_at DESC, id DESC)` 覆盖索引。
