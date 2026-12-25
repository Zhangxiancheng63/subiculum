---
title: ADR-022 在线字段重构兼容演进方案
canonical_id: alpha-core/021-schema-expand-contract.md
note_type: adr
status: active
tags:
- database
- migration
- zero-downtime
aliases:
- parallel change
- 在线改表
summary: 通过四阶段双写迁移实现零停机字段重命名与类型变更。
---

## 为何禁止直接改列

滚动发布期间新旧版本应用实例同时在线，直接执行 `ALTER TABLE ... RENAME COLUMN` 会导致未升级的老实例立刻报错。

## 四阶段演进

1. **Expand**：新增可空目标列（及并发构建索引 `CREATE INDEX CONCURRENTLY`），对线上读写零阻塞。
2. **Dual-Write**：新版本应用双写新旧两列，读路径优先读旧列或按灰度开关比对差异。
3. **Backfill**：以限速小批次脚本补齐历史行并验证行数与抽样哈希一致，切换读路径到新列。
4. **Contract**：观察完整一个发布周期且确认零老代码读取后，再删除旧列与双写逻辑。
