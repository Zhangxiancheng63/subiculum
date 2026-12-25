---
title: '429 与 503 重试语义区分表（值班处置清单 #41）'
canonical_id: beta-api/041-err-rate-codes-oncall-checklist-041.md
note_type: reference
status: active
tags:
- http
- error-handling
- oncall-checklist
aliases:
- HTTP_429 值班处置清单
- 错误码与契约 r041
summary: 针对 iam-broker 的错误码与契约场景，提供一线值班人员五分钟内可执行的定位顺序、降级开关与升级判断依据。
---

## 值班五分钟快查

1. 收到 `iam-broker` 告警后先核对近 `5` 分钟错误率是否突破 `7.5%` 以及 `api-facade` 是否有同步波动。
2. 检查运行时配置 `HTTP_429` 与 `HTTP_503` 是否在近期变更中偏离基线（参考编号 `r041`）。
3. 若判定受配额限流与过载区分或客户端退避影响，立即按应急开关收敛 `retryable_flag` 并记录示例节点 `198.51.100.15` 状态快照。

## 升级条件

止血后若 p99 仍停留在 `389ms` 以上超过 `5` 分钟，升级至领域值班负责人协同排查可观测归因。
