---
title: 网关自适应并发限制与排队控制
canonical_id: beta-api/018-adaptive-concurrency.md
note_type: design
status: active
tags:
- rate-limit
- concurrency
- littles-law
aliases:
- Vegas limiter
- 自适应限流
summary: 依据实时往返时延动态调节在途请求上限，取代僵化的静态 QPS 阈值。
---

## 静态阈值痛点

机器扩缩容或混合轻重接口时，固定 QPS 阈值要么在低峰误杀正常请求，要么在慢 SQL 拉高时放进过多并发导致队列雪崩。

## 动态调控思路

基于利特尔法则（Little's Law: `L = λ × W`）持续采样最小基准往返耗时 `min_rtt` 与近期 `p90_rtt`：

- 当排队导致 RTT 显著偏离基准时，逐步收紧最大 `inflight` 上限（乘性下降或扣减步长）。
- 当 RTT 平稳贴近基准且无丢包时，缓步增加探测额度。
- 超出在途上限的请求立即快速失败（fail-fast）并返回 `503` 与退避提示，保护核心进程响应性。
