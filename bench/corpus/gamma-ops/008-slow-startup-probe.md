---
title: 慢启动服务初始化宽限窗口配置
canonical_id: gamma-ops/008-slow-startup-probe.md
note_type: troubleshooting
status: active
tags:
- kubernetes
- probes
- startup
aliases:
- startupProbe
- 启动死循环
summary: 保护需要加载大模型或字典文件的应用不被存活探针误杀陷入 CrashLoopBackOff。
---

## 典型误配

若未配置独立的启动探针，而 `livenessProbe` 的 `initialDelaySeconds + periodSeconds * failureThreshold` 小于实际冷启耗时，容器就会在加载第 90 秒时被反复 SIGTERM 重启。

## 解决方案

引入独立的 `startupProbe` 接管初始化阶段，待其首次成功后才会激活 `livenessProbe` 与 `readinessProbe`：

```yaml
startupProbe:
  httpGet: { path: /healthz/live, port: 8080 }
  periodSeconds: 5
  failureThreshold: 36  # 最长容忍 180 秒冷启动
```

同时避免盲目拉大 `livenessProbe` 超时时间，保证运行期真实死锁仍能被快速发现。
