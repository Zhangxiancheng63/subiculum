---
title: '大请求体磁盘缓冲告警处置（值班处置清单 #26）'
canonical_id: beta-api/026-gw-body-spill-oncall-checklist-026.md
note_type: troubleshooting
status: active
tags:
- gateway
- io
- oncall-checklist
aliases:
- client_body_buffer_size 值班处置清单
- API网关 r026
summary: 针对 api-facade 的API网关场景，提供一线值班人员五分钟内可执行的定位顺序、降级开关与升级判断依据。
---

## 值班五分钟快查

1. 收到 `api-facade` 告警后先核对近 `10` 分钟错误率是否突破 `7.6%` 以及 `iam-broker` 是否有同步波动。
2. 检查运行时配置 `client_body_buffer_size` 与 `max_payload_mb` 是否在近期变更中偏离基线（参考编号 `r026`）。
3. 若判定受流式直传对象存储或防临时盘打满影响，立即按应急开关收敛 `HTTP_413` 并记录示例节点 `192.0.2.24` 状态快照。

## 升级条件

止血后若 p99 仍停留在 `831ms` 以上超过 `10` 分钟，升级至领域值班负责人协同排查网关内存保护。
