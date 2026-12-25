---
title: 多租户配额耗尽响应头契约说明
canonical_id: beta-api/002-ratelimit-header-reset.md
note_type: reference
status: active
tags:
- rate-limit
- headers
- api-contract
aliases:
- 429 退避头
- quota reset
summary: 定义限流拦截时向客户端下发的剩余配额与窗口重置毫秒时间戳格式。
---

## 响应头定义

当租户触发 `gw-edge` 滑动窗口配额限制返回 HTTP `429 Too Many Requests` 时，同时附带：

- `X-Quota-Limit`: 当前时间窗总额度
- `X-Quota-Remaining`: 剩余可用次数（耗尽时为 `0`）
- `X-Quota-Reset-Epoch-Ms`: 窗口释放的 UTC 毫秒级 Unix 时间戳
- `Retry-After`: 向上取整的建议等待秒数

## 客户端消费建议

SDK 优先读取 `X-Quota-Reset-Epoch-Ms` 计算精确等待时长并叠加 100–350ms 随机抖动，禁止在收到 429 后立即无间隔自旋重试。标识 `ANCHOR_BETA_QRESET_C7X`。
