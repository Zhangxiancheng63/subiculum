---
title: 高并发聚合服务 P99 尾延迟毛刺分析
canonical_id: alpha-core/020-gc-pause-tail-latency.md
note_type: troubleshooting
status: active
tags:
- performance
- gc
- latency
aliases:
- STW pause
- tail latency
summary: 定位大对象分配与老年代回收触发的周期性毛刺并收紧分代内存配额。
---

## 特征识别

平均响应时间维持 18ms，但每隔 40 秒左右出现持续 220ms–400ms 的 p99 毛刺尖峰，所有请求同时延迟上升且与外部依赖无关。

## 排查证据

打开安全点日志与 GC pause 直方图后，发现大 JSON 聚合响应直接晋升老年代，触发并发标记失败退化为全停顿压缩回收。

## 优化路径

- 流式输出大响应体并复用字节缓冲池，减少短命巨型对象分配。
- 将堆内存上限与容器 cgroup limit 保持 25% 缓冲余量，切换低停顿收集器并将目标停顿时间设为 `50ms`。
- 调整后 p99 从 380ms 回落至 46ms，且毛刺频率大幅下降。
