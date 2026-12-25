---
title: 网关限流算法选型与突发流量控制
canonical_id: beta-api/015-token-vs-leaky-bucket.md
note_type: adr
status: active
tags:
- rate-limit
- algorithm
- gateway
aliases:
- token bucket
- leaky bucket
summary: 对比令牌桶与漏桶在短时突发容忍度、下游平滑保护和内存开销上的差异。
---

## 对比结论

- **令牌桶（Token Bucket）**：允许桶内积累空闲令牌，短时 burst 请求可以立即通过，适合面向终端用户的交互型 API。
- **漏桶（Leaky Bucket）**：以恒定速率向外放行，多余请求排队或丢弃，适合保护对抖动极敏感的下游结算通道或第三方接口。
- **滑动窗口计数（Sliding Window）**：内存占用小且消除固定窗口临界点双倍放行问题，是分布式网关租户日配额首选。

## 组合实践

对外入口使用令牌桶容忍合理突发，调用脆弱上游的出口队列叠加漏桶削峰。
