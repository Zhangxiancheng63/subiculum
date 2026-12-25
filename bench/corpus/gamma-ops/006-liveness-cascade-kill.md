---
title: Kubernetes 存活探针与依赖解耦原则
canonical_id: gamma-ops/006-liveness-cascade-kill.md
note_type: adr
status: active
tags:
- kubernetes
- probes
- reliability
aliases:
- liveness probe
- 级联重启
summary: 区分存活检查与就绪检查边界，严禁将外部数据库/缓存可用性接入存活探针。
---

## 设计反模式

把外部 Redis、消息队列或下游 HTTP 探活逻辑放进 `livenessProbe` 后，一旦依赖组件短暂不可用，所有健康但暂时受阻的 Pod 会被同时判死重启，把局部降级放大成全量冷启动风暴。

## 正确边界

- `livenessProbe` 只检查 **本进程自身是否死锁或事件循环假死**（轻量内存状态端点），绝不穿透查外部依赖。
- `readinessProbe` 负责决定是否从 Service 摘除流量，可适当检测关键本地连接状态，但需配置合理的 `failureThreshold` 防止抖动反复摘挂。
