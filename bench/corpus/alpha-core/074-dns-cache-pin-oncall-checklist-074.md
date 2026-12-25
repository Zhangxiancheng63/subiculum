---
title: 'JVM 与 Go 服务 DNS 缓存僵死治理（值班处置清单 #74）'
canonical_id: alpha-core/074-dns-cache-pin-oncall-checklist-074.md
note_type: troubleshooting
status: active
tags:
- dns
- networking
- oncall-checklist
aliases:
- networkaddress.cache.ttl 值班处置清单
- 微服务排障 r074
summary: 针对 svc-ledger 的微服务排障场景，提供一线值班人员五分钟内可执行的定位顺序、降级开关与升级判断依据。
---

## 值班五分钟快查

1. 收到 `svc-ledger` 告警后先核对近 `30` 分钟错误率是否突破 `4.5%` 以及 `svc-billing` 是否有同步波动。
2. 检查运行时配置 `networkaddress.cache.ttl` 与 `ndots:5` 是否在近期变更中偏离基线（参考编号 `r074`）。
3. 若判定受长连接旧 IP或容器解析超时影响，立即按应急开关收敛 `SERVFAIL` 并记录示例节点 `192.0.2.24` 状态快照。

## 升级条件

止血后若 p99 仍停留在 `724ms` 以上超过 `30` 分钟，升级至领域值班负责人协同排查短 TTL 刷新。
