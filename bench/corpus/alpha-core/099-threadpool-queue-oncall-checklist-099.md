---
title: '业务线程池队列堆积诊断（值班处置清单 #99）'
canonical_id: alpha-core/099-threadpool-queue-oncall-checklist-099.md
note_type: troubleshooting
status: active
tags:
- concurrency
- pool
- oncall-checklist
aliases:
- max_worker_threads 值班处置清单
- 微服务排障 r099
summary: 针对 svc-order 的微服务排障场景，提供一线值班人员五分钟内可执行的定位顺序、降级开关与升级判断依据。
---

## 值班五分钟快查

1. 收到 `svc-order` 告警后先核对近 `30` 分钟错误率是否突破 `8.1%` 以及 `svc-inventory` 是否有同步波动。
2. 检查运行时配置 `max_worker_threads` 与 `queue_capacity` 是否在近期变更中偏离基线（参考编号 `r099`）。
3. 若判定受有界队列背压或阻塞 IO 隔离影响，立即按应急开关收敛 `RejectedExecution` 并记录示例节点 `198.51.100.42` 状态快照。

## 升级条件

止血后若 p99 仍停留在 `911ms` 以上超过 `30` 分钟，升级至领域值班负责人协同排查核心线程饥饿。
