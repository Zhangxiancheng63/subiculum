---
title: 分布式链路尾部采样等待窗口调优
canonical_id: gamma-ops/004-otel-tail-sampling.md
note_type: guide
status: active
tags:
- opentelemetry
- tracing
- observability
aliases:
- tail sampling
- Collector 配置
summary: 合理设定采集器缓冲决策窗口，避免跨服务慢调用错误链路在收尾前被误丢。
---

## 问题现象

线上报警捕获到 `500` 错误及 `trace_id`，但在追踪后端检索不到对应的完整 Span 树。

## 参数分析

Collector 尾部采样配置了 `tail_sampling_decision_wait: 2s`，而下游慢调用或异步回调在第 6 秒才抛出异常。决策窗口到期时只看到前半段正常 Span，系统按 1% 普通流量规则丢弃了整条链路。

## 调整方案

- 按业务 p99.9 端到端时长设置 `tail_sampling_decision_wait: 15s`，并同步评估内存缓冲上限 `num_traces`。
- 按 `trace_id` 对上游网关到采样器做一致性哈希路由，确保同一链路的全部 Span 落入同一 Collector 副本。标号 `ANCHOR_GAMMA_OTELW_Y6K`。
