---
title: 长周期履约流程 Saga 逆向编排规范
canonical_id: alpha-core/023-saga-compensation.md
note_type: design
status: active
tags:
- distributed-tx
- saga
- workflow
aliases:
- Saga 补偿
- 编排模式
summary: 定义多步骤异步流程在部分失败时按严格逆序执行可重试补偿的操作契约。
---

## 核心取舍

纯事件编舞（choreography）在步骤超过 4 个后极易出现隐式依赖环与补偿竞态。关键履约链路建议改为带持久化状态表的轻量编排器（orchestration），但仍保留每步本地事务自治。

## 逆向执行约束

- 每个正向步骤 `S_i` 必须登记对应的幂等补偿动作 `C_i`，并在状态机记录已确认完成的栈帧。
- 若第 `k` 步终态失败，严格按 `C_{k-1} -> C_{k-2} -> ... -> C_1` 逆序推进；每步补偿允许无限安全重试并设置死信人工介入告警。
- 区分“可撤回的中间态”与“不可逆外部副作用（如短信发送）”，不可逆动作务必置于 Pivot Transaction 之后。
