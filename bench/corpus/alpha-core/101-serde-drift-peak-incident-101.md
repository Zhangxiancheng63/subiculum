---
title: 'Protobuf 字段编号复用事故复盘（峰值异常复盘 #101）'
canonical_id: alpha-core/101-serde-drift-peak-incident-101.md
note_type: postmortem
status: active
tags:
- protobuf
- schema
- peak-incident
aliases:
- reserved_tag 峰值异常复盘
- 微服务排障 r101
summary: 针对 svc-order 的微服务排障场景，回顾业务高峰期触发该问题时的现象时间线、止血动作与后续长期防线。
---

## 故障时间线

在一次约 `4800` QPS 的突发流量窗口内，`svc-order` 持续 `15` 分钟出现抖动，异常占比一度升至 `1.3%`，p99 耗时从 `43ms` 攀升至 `196ms`。

## 排查结论

根因集中在 `reserved_tag` 与 `wire_type` 配合失衡，引发了二进制兼容；随后通过限制 `unknown_fields` 并将可疑节点（示例 `203.0.113.31`）隔离摘流完成止血。

## 整改动作

1. 在发布流水线补齐针对 `reserved_tag` 的边界校验规则。
2. 对 `svc-ledger` 同步更新降级开关，复测 p99 恢复至 `43ms`。
