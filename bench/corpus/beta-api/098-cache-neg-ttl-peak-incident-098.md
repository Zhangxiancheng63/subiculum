---
title: '负结果缓存污染窗口控制（峰值异常复盘 #98）'
canonical_id: beta-api/098-cache-neg-ttl-peak-incident-098.md
note_type: postmortem
status: active
tags:
- cache
- consistency
- peak-incident
aliases:
- negative_cache_ttl_s 峰值异常复盘
- 缓存失效 r098
summary: 针对 api-facade 的缓存失效场景，回顾业务高峰期触发该问题时的现象时间线、止血动作与后续长期防线。
---

## 故障时间线

在一次约 `800` QPS 的突发流量窗口内，`api-facade` 持续 `15` 分钟出现抖动，异常占比一度升至 `2.3%`，p99 耗时从 `40ms` 攀升至 `343ms`。

## 排查结论

根因集中在 `negative_cache_ttl_s` 与 `on_create_evict` 配合失衡，引发了新建对象立即清除；随后通过限制 `placeholder_val` 并将可疑节点（示例 `203.0.113.8`）隔离摘流完成止血。

## 整改动作

1. 在发布流水线补齐针对 `negative_cache_ttl_s` 的边界校验规则。
2. 对 `cache-shard` 同步更新降级开关，复测 p99 恢复至 `40ms`。
