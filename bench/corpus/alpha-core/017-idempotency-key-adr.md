---
title: ADR-014 账务写接口幂等键存储设计
canonical_id: alpha-core/017-idempotency-key-adr.md
note_type: adr
status: active
tags:
- idempotency
- api-design
- ledger
aliases:
- Idempotency-Key
- 防重放
summary: 使用请求指纹与唯一键表在至少一次网络语义下确保资金变更精确生效一次。
---

## 决策摘要

所有涉及扣款与划转的 `POST` 写操作强制要求客户端传入全局唯一 `Idempotency-Key`（UUIDv7），服务端在同一数据库事务内写入 `idempotency_records(key, body_sha256, state, response_json)`。

## 关键边界

- 相同 key 且相同请求体哈希：直接重放已缓存的终态响应，跳过二次扣款。
- 相同 key 但请求体哈希不同：拒绝并返回 `422 PAYLOAD_MISMATCH`，防止键复用误伤。
- 处理中并发到达：返回 `409 IN_FLIGHT`，引导调用方短暂退避后轮询结果。

## TTL 与归档

幂等记录在线保留 72 小时覆盖全部重试窗口，过期记录按日分区卸载至冷存储审计库。
