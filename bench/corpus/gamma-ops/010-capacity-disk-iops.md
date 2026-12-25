---
title: 写密集节点磁盘吞吐与容量水位估算
canonical_id: gamma-ops/010-capacity-disk-iops.md
note_type: guide
status: active
tags:
- capacity
- storage
- iops
aliases:
- disk IOPS
- 容量规划
summary: 核算 WAL 写入、压实合并与峰值并发下的存储带宽及队列深度冗余。
---

## 瓶颈特征

CPU 利用率偏低而请求耗时陡增，监控中 `node_disk_io_time_seconds_total` 接近 100%、`await` 跃升至数十毫秒且进程大量处于 `D` 不可中断睡眠态。

## 估算公式

- 峰值所需 IOPS = `(业务写 TPS × 单写平均刷盘次数 + 后台 Compaction/Backup 放大系数) × 1.5 安全余量`。
- 存储空间预留：活跃数据 + 预写日志保留上限 + 快照临时副本 + 至少 25% SSD 磨损均衡/防写放大余量。
- 压测必须模拟真实数据体量与持续写入 20 分钟以上，防止仅测出操作系统页缓存假象。
