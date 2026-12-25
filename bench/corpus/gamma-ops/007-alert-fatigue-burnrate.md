---
title: 多窗口错误预算告警降噪方案
canonical_id: gamma-ops/007-alert-fatigue-burnrate.md
note_type: guide
status: active
tags:
- alerting
- oncall
- slo
aliases:
- alert fatigue
- 值班降噪
summary: 将瞬时毛刺类 cause-based 告警迁移为面向用户体验与持续时间的分级通知。
---

## 告警疲劳诱因

直接按单机 CPU 飙高、单次 5xx 尖峰或 1 分钟短窗口阈值发送短信/电话，会产生大量自动恢复的无效噪声，削弱值班人员对真正故障的敏感度。

## 分级重构

1. **P0 即时呼叫（Page）**：仅面向用户可见的核心成功率/延迟症状，且短长双窗口同时异常才触发。
2. **P1 工作时段工单（Ticket）**：缓慢耗尽预算的趋势性问题或冗余节点减员，异步进队列次日处理。
3. **仅看板记录**：单机资源波动与可自动愈合事件仅留指标记录与抑制规则，每季度清理 30 天内零动作规则。
