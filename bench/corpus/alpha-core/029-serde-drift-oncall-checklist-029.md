---
title: 'Protobuf 字段编号复用事故复盘（值班处置清单 #29）'
canonical_id: alpha-core/029-serde-drift-oncall-checklist-029.md
note_type: postmortem
status: active
tags:
- protobuf
- schema
- oncall-checklist
aliases:
- reserved_tag 值班处置清单
- 微服务排障 r029
summary: 针对 svc-ledger 的微服务排障场景，提供一线值班人员五分钟内可执行的定位顺序、降级开关与升级判断依据。
---

## 值班五分钟快查

1. 收到 `svc-ledger` 告警后先核对近 `10` 分钟错误率是否突破 `5.1%` 以及 `svc-billing` 是否有同步波动。
2. 检查运行时配置 `reserved_tag` 与 `wire_type` 是否在近期变更中偏离基线（参考编号 `r029`）。
3. 若判定受二进制兼容或字段废弃保留影响，立即按应急开关收敛 `unknown_fields` 并记录示例节点 `192.0.2.10` 状态快照。

## 升级条件

止血后若 p99 仍停留在 `211ms` 以上超过 `10` 分钟，升级至领域值班负责人协同排查灰度解码异常。
