---
title: '业务线程池队列堆积诊断（峰值异常复盘 #51）'
canonical_id: alpha-core/051-threadpool-queue-peak-incident-051.md
note_type: postmortem
status: active
tags:
- concurrency
- pool
- peak-incident
aliases:
- max_worker_threads 峰值异常复盘
- 微服务排障 r051
summary: 针对 svc-ledger 的微服务排障场景，回顾业务高峰期触发该问题时的现象时间线、止血动作与后续长期防线。
---

## 故障时间线

在一次约 `1400` QPS 的突发流量窗口内，`svc-ledger` 持续 `5` 分钟出现抖动，异常占比一度升至 `5.3%`，p99 耗时从 `34ms` 攀升至 `320ms`。

## 排查结论

根因集中在 `max_worker_threads` 与 `queue_capacity` 配合失衡，引发了有界队列背压；随后通过限制 `RejectedExecution` 并将可疑节点（示例 `203.0.113.8`）隔离摘流完成止血。

## 整改动作

1. 在发布流水线补齐针对 `max_worker_threads` 的边界校验规则。
2. 对 `svc-order` 同步更新降级开关，复测 p99 恢复至 `34ms`。
