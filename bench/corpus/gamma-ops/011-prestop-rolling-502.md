---
title: 滚动发版零中断摘流时序手册
canonical_id: gamma-ops/011-prestop-rolling-502.md
note_type: runbook
status: active
tags:
- kubernetes
- deployment
- zero-downtime
aliases:
- rolling update
- Endpoint sync
summary: 协调控制面端点传播延迟与容器停机顺序，消除滚动替换时的瞬时 502。
---

## 竞争时序

Pod 被标记 `Terminating` 后，API Server 并行执行两件事：向 kubelet 下发 `SIGTERM` 与更新 `EndpointSlice` 通知网关/kube-proxy 摘除 IP。若进程瞬间关闭监听端口，尚未知情的上游网关就会把新流量打进已拒绝连接的旧实例。

## 标准时序

1. 在 `lifecycle.preStop` 中配置 `sleep 10`（覆盖控制面规则同步与长连接摘流传播时间）。
2. 等待期间保持旧进程继续正常处理已路由请求，但 `readinessProbe` 同步返回未就绪。
3. 随后才处理 `SIGTERM` 关闭监听套接字、排空在途请求并冲刷遥测缓冲。
