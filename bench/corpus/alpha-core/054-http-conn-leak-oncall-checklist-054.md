---
title: '异步 HTTP 客户端响应体未关闭泄漏（值班处置清单 #54）'
canonical_id: alpha-core/054-http-conn-leak-oncall-checklist-054.md
note_type: troubleshooting
status: active
tags:
- http
- leak
- oncall-checklist
aliases:
- max_keepalive_connections 值班处置清单
- 微服务排障 r054
summary: 针对 svc-inventory 的微服务排障场景，提供一线值班人员五分钟内可执行的定位顺序、降级开关与升级判断依据。
---

## 值班五分钟快查

1. 收到 `svc-inventory` 告警后先核对近 `10` 分钟错误率是否突破 `5.0%` 以及 `svc-billing` 是否有同步波动。
2. 检查运行时配置 `max_keepalive_connections` 与 `CLOSE_WAIT` 是否在近期变更中偏离基线（参考编号 `r054`）。
3. 若判定受连接无法归还或半关闭套接字影响，立即按应急开关收敛 `pool_timeout` 并记录示例节点 `192.0.2.24` 状态快照。

## 升级条件

止血后若 p99 仍停留在 `341ms` 以上超过 `10` 分钟，升级至领域值班负责人协同排查上下文管理器。
