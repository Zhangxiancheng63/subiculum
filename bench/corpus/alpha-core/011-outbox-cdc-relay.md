---
title: Transactional Outbox 本地消息表与幂等投递
canonical_id: alpha-core/011-outbox-cdc-relay.md
note_type: adr
status: active
tags:
- outbox
- messaging
- reliability
aliases:
- 本地消息表
- 可靠事件投递
summary: 通过业务表与发件箱表同库原子提交解耦数据库写入与消息队列发布。
---

## 决策背景

业务代码先提交关系库再直接调用 MQ 客户端存在双写故障窗：进程崩溃会导致业务成功而事件丢失，反向先发 MQ 则可能因回滚发出幽灵事件。

## 核心方案

1. 业务表变更与 `outbox_events(event_id, topic, payload_json, published_at)` 插入放在同一个本地 ACID 事务内提交。
2. 独立中继进程（Relay）轮询或经 CDC 捕获未发布事件，至少一次（at-least-once）投递至消息代理后标记状态。
3. 下游消费者维护 `consumed_event_ids` 唯一索引表，在同一事务内判重并执行业务变更，达成端到端等效精确一次（effectively-once）。

## 清理策略

已投递且超过 7 天的事件按分区归档或 `DROP PARTITION`，防止发件箱表持续膨胀拖慢轮询索引。
