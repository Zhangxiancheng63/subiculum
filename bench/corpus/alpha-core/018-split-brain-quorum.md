---
title: ADR-019 多机房脑裂防护与多数派仲裁
canonical_id: alpha-core/018-split-brain-quorum.md
note_type: adr
status: active
tags:
- raft
- quorum
- multi-region
aliases:
- majority quorum
- 分区容错
summary: 采用奇数投票节点与跨区仲裁机制消除网络隔断引发的双主并发写入。
---

## 架构原则

双中心对称部署在专线中断时无法靠自身投票区分“对端宕机”与“链路中断”。本系统采用三可用区（AZ-A / AZ-B / AZ-C，其中 C 为轻量 Witness 仲裁节点）构成 majority quorum（N=3，Q=2）。

## 行为约束

- 任一孤立分区若持有票数 `< floor(N/2) + 1`，必须主动降级为只读模式并拒收任何主写请求。
- 禁止配置激进的自动摘除强制升主脚本；确需灾难切换时由人工在控制面显式 `bump epoch` 并归档旧分支日志。
- 复制通道携带单调 `(epoch, seq)` 水位，恢复后拒绝低 epoch 节点反向覆盖新主。
