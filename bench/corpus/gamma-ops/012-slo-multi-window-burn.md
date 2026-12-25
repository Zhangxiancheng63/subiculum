---
title: SLO 误差预算与多窗口燃烧率定义
canonical_id: gamma-ops/012-slo-multi-window-burn.md
note_type: reference
status: active
tags:
- slo
- alerting
- reliability
aliases:
- burn rate
- error budget
summary: 结合长短滑动窗口消耗速率量化故障紧迫程度，兼顾检出速度与低误报。
---

## 预算定义

假设 30 天可用性 SLO 为 `99.9%`，则总误差预算为 `0.1%`（约 43.2 分钟等效全挂）。燃烧率 `1x` 代表恰好 30 天耗尽预算。

## 双窗口分级矩阵

| 严重级别 | 长/短窗口 | 燃烧率阈值 | 预算消耗 | 响应渠道 |
|---|---|---|---|---|
| 紧急 Page | `1h / 5m` | `14.4x` | 2% | 立即电话呼叫 |
| 高优 Page | `6h / 30m` | `6.0x` | 5% | 值班告警群+呼醒 |
| 缓升 Ticket | `3d / 6h` | `1.0x` | 10% | 工作日工单 |

只有长短窗口同时越线才触发，有效过滤已结束的短时毛刺。
