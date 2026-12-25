---
title: 渐进发布异常自动回滚门禁
canonical_id: gamma-ops/009-canary-rollback-gate.md
note_type: design
status: active
tags:
- cicd
- canary
- rollback
aliases:
- 金丝雀发布
- 自动回滚
summary: 基于基线对照指标在小流量阶段自动熔断并切回稳定版本。
---

## 门禁逻辑

发布编排按 `5% -> 25% -> 50% -> 100%` 阶梯放量，每个阶段强制停留 `5 分钟` 观察期并比对金丝雀组与基线组：

- 5xx 错误率相对增幅超过 `0.5%` 或 p99 延迟高于基线 `30%` 且样本量 `>= 200`：自动暂停放量并切回前一稳定 ReplicaSet。
- 若基线指标缺失或采集器断流，采用 fail-closed 策略冻结发布等待人工确认。
- 回滚完成后自动保存现场日志快照与镜像摘要供复盘。
