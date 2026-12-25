---
title: TCC 分布式事务防空回滚与悬挂状态机
canonical_id: alpha-core/010-tcc-empty-rollback.md
note_type: design
status: active
tags:
- distributed-tx
- tcc
- idempotency
aliases:
- TCC 悬挂
- 空回滚保护
summary: 利用事务控制表记录 Try/Confirm/Cancel 三态流转，杜绝异常乱序引发资源永久冻结。
---

## 状态乱序模型

在 Try-Confirm-Cancel 协议中，若 Try 分支因网络抖动滞后于 Cancel 到达参与者，参与者会先遭遇“空回滚”（找不到预留记录），随后迟到的 Try 再次冻结资源且永无后续撤销信号，形成资源悬挂。

## 控制表设计

维护独立 `tx_branch_log(xid, branch_id, phase)` 唯一主键表：

- `Cancel` 到达时若发现无记录，先插入 `phase='CANCELED'` 占位墓碑再返回成功（防空回滚）。
- `Try` 执行时若插入冲突或已见 `CANCELED` 标记，立即拒绝冻结并返回失败（防悬挂）。
- `Confirm` 与 `Cancel` 自身均需幂等可重入。

## 巡检兜底

后台对账任务扫描超过 10 分钟仍停留在 `TRYING` 的记录，按协调者全局状态推进终态收口。
