---
title: 微服务链路级重试放大与预算熔断
canonical_id: alpha-core/015-grpc-retry-storm.md
note_type: postmortem
status: active
tags:
- microservices
- retry
- resilience
aliases:
- retry amplification
- 雪崩复盘
summary: 消除多层调用栈叠乘重试次数导致的故障放大与恢复期拥塞。
---

## 事故经过

网关、订单服务、账务服务各自配置了 3 次同步重试。底层存储发生 1.2 秒抖动后，单次外部请求被放大为 `3 × 3 × 3 = 27` 倍流量洪峰，将本应快速恢复的节点彻底压垮。

## 治理规范

- **只在最靠近失败源的一层重试**，向上层透传明确的可重试/不可重试标志（如 `non_retryable`）。
- 为客户端配置令牌桶重试预算（Retry Budget）：重试流量不得超过正常请求数的 10%。
- 使用指数退避加随机抖动，并禁止对超时已接近上游 Deadline 剩余时间的请求继续重发。
