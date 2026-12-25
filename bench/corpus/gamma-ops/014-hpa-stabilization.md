---
title: 弹性伸缩防抖动与冷启预留策略
canonical_id: gamma-ops/014-hpa-stabilization.md
note_type: guide
status: active
tags:
- kubernetes
- hpa
- autoscaling
aliases:
- stabilizationWindowSeconds
- 缩容防抖
summary: 配置非对称扩缩容速率窗口，避免流量小幅波动导致副本反复创建销毁。
---

## 非对称原则

流量上涨要快速响应，流量回落必须保守确认：

```yaml
behavior:
  scaleUp:
    stabilizationWindowSeconds: 30
    policies:
      - { type: Percent, value: 100, periodSeconds: 60 }
  scaleDown:
    stabilizationWindowSeconds: 300
    policies:
      - { type: Percent, value: 20, periodSeconds: 120 }
```

## 配合要求

目标 CPU 水位维持 `60%–65%` 而非 `85%`，为容器调度、镜像拉取和预热窗口留足缓冲，防止波峰突袭时无余量承接。
