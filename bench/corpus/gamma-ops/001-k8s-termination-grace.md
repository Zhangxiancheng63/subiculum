---
title: 容器优雅退出宽限时长对齐规范
canonical_id: gamma-ops/001-k8s-termination-grace.md
note_type: troubleshooting
status: active
tags:
- kubernetes
- lifecycle
- shutdown
aliases:
- SIGKILL
- preStop
summary: 修复宽限期小于前置等待脚本导致的请求硬截断与未 flush 日志丢失。
---

## 现象与原因

发布时总有少量在途请求被重置连接且退出清理钩子未打印日志。检查 Manifest 发现 `preStop` 执行了 `sleep 25`，而 `terminationGracePeriodSeconds` 仍沿用默认值 `30`，留给进程处理 SIGTERM 的实际窗口只剩 5 秒，随后直接遭 `SIGKILL` 强杀。

## 正确公式

`terminationGracePeriodSeconds >= preStop_duration + max_inflight_request_drain + buffer(10s)`。例如 `preStop` 等待 15 秒、最长请求 20 秒，则配置 `terminationGracePeriodSeconds: 45`。核验标号 `ANCHOR_GAMMA_GRACE_B5N`。
