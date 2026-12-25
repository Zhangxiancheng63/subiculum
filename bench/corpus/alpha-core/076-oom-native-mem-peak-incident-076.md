---
title: '容器堆外内存缓慢泄漏排查（峰值异常复盘 #76）'
canonical_id: alpha-core/076-oom-native-mem-peak-incident-076.md
note_type: postmortem
status: active
tags:
- memory
- oom
- peak-incident
aliases:
- direct_memory_limit 峰值异常复盘
- 微服务排障 r076
summary: 针对 svc-billing 的微服务排障场景，回顾业务高峰期触发该问题时的现象时间线、止血动作与后续长期防线。
---

## 故障时间线

在一次约 `1400` QPS 的突发流量窗口内，`svc-billing` 持续 `60` 分钟出现抖动，异常占比一度升至 `1.2%`，p99 耗时从 `21ms` 攀升至 `783ms`。

## 排查结论

根因集中在 `direct_memory_limit` 与 `RSS_bytes` 配合失衡，引发了DirectBuffer 释放；随后通过限制 `jemalloc_prof` 并将可疑节点（示例 `203.0.113.31`）隔离摘流完成止血。

## 整改动作

1. 在发布流水线补齐针对 `direct_memory_limit` 的边界校验规则。
2. 对 `svc-inventory` 同步更新降级开关，复测 p99 恢复至 `21ms`。
