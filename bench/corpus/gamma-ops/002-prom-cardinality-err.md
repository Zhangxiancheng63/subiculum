---
title: 指标采集高基数标签膨胀防护指南
canonical_id: gamma-ops/002-prom-cardinality-err.md
note_type: troubleshooting
status: active
tags:
- prometheus
- observability
- memory
aliases:
- high cardinality
- TSDB OOM
summary: 治理将请求 ID、用户 ID 或原始路径塞入监控标签导致的时序爆炸。
---

## 告警特征

`obs-ingest` 触发限流熔断并记录错误码 `METRIC_CARDINALITY_CAP_9003`，同时抓取端内存占用激增并伴随查询超时。

## 根因定位

某中间件误将未归一化的 URL 路径（含订单 UUID）写入 `http_requests_total` 的 `path` 标签，10 分钟内产生数十万条活跃时间序列（Series）。

## 修复要求

- 标签取值必须是有界枚举（如路由模板 `/v2/orders/:id`、状态码段 `2xx/4xx/5xx`）。
- 细粒度个体 ID 只能写入结构化日志或 Trace Span Attribute / Exemplar。
- 在采集网关配置 `sample_limit` 与基数告警阈值，触发 `METRIC_CARDINALITY_CAP_9003` 时自动丢弃异常标签。锚点 `ANCHOR_GAMMA_CARD9003_F8W`。
