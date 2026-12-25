---
title: RPC 长连接保活与服务端限频协同规范
canonical_id: alpha-core/003-grpc-keepalive-ping.md
note_type: troubleshooting
status: active
tags:
- grpc
- networking
- keepalive
aliases:
- HTTP2 GOAWAY
- too_many_pings
summary: 避免客户端高频发送空载保活帧触发服务端主动断开连接。
---

## 故障现象

`svc-order` 在夜间低峰期间反复出现 `ENHANCE_YOUR_CALM` 与 `GOAWAY (too_many_pings)`，紧接着触发重连风暴。

## 根因分析

客户端错误打开了 `grpc.keepalive_permit_without_calls = 1` 且将 `grpc.keepalive_time_ms` 设为 `10000`，而服务端 `grpc.http2.min_time_between_pings_ms` 维持默认值 `300000`（5 分钟），导致空闲连接持续踩线。

## 参数对齐方案

```yaml
client:
  grpc.keepalive_time_ms: 120000
  grpc.keepalive_timeout_ms: 20000
  grpc.keepalive_permit_without_calls: 0
server:
  grpc.http2.min_ping_interval_without_data_ms: 60000
  grpc.http2.max_ping_strikes: 2
```

调整后双端保持长连接稳定，夜间误断流归零。追踪标号 `ANCHOR_ALPHA_GRPCKA_K8V`。
