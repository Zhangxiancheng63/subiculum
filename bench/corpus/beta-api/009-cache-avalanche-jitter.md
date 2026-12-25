---
title: Redis 缓存键集体过期雪崩防护
canonical_id: beta-api/009-cache-avalanche-jitter.md
note_type: guide
status: active
tags:
- redis
- cache
- stability
aliases:
- cache avalanche
- TTL 离散化
summary: 分散批量预热缓存的到期时间，避免整点集体失效瞬间击穿数据库。
---

## 典型成因

离线任务批量导入热点数据时统一设置了固定 `EXPIRE 3600`，导致所有键在整点同时过期，业务读请求在同一秒内全部回源主库。

## 防护措施

1. 在基础 TTL 上叠加随机抖动：`ttl = base_ttl + random.randint(0, base_ttl // 5)`。
2. 核心低频变更字典数据设为永不过期，由后台异步任务按版本滚动刷新。
3. 叠加本地进程级 L1 短缓存（5–15 秒）与熔断降级兜底，极端情况下返回上一版只读快照。
