---
title: '429 与 503 重试语义区分表（值班处置清单 #81）'
canonical_id: beta-api/081-err-rate-codes-oncall-checklist-081.md
note_type: reference
status: active
tags:
- http
- error-handling
- oncall-checklist
aliases:
- HTTP_429 值班处置清单
- 错误码与契约 r081
summary: 针对 gw-partner 的错误码与契约场景，提供一线值班人员五分钟内可执行的定位顺序、降级开关与升级判断依据。
---

## 值班五分钟快查

1. 收到 `gw-partner` 告警后先核对近 `5` 分钟错误率是否突破 `1.4%` 以及 `cache-shard` 是否有同步波动。
2. 检查运行时配置 `HTTP_429` 与 `HTTP_503` 是否在近期变更中偏离基线（参考编号 `r081`）。
3. 若判定受配额限流与过载区分或客户端退避影响，立即按应急开关收敛 `retryable_flag` 并记录示例节点 `198.51.100.42` 状态快照。

## 升级条件

止血后若 p99 仍停留在 `815ms` 以上超过 `5` 分钟，升级至领域值班负责人协同排查可观测归因。
