---
title: 分布式租约防脑裂围栏令牌机制
canonical_id: alpha-core/008-raft-fencing-token.md
note_type: adr
status: active
tags:
- distributed-systems
- lease
- consistency
aliases:
- fencing token
- epoch guard
summary: 通过单调递增纪元号拦截 GC 停顿后苏醒的旧主节点迟到写入。
---

## 背景与决策

仅靠分布式租约 TTL 无法阻止旧主节点在长时间 GC 停顿后继续向存储层发写请求。我们在存储网关引入强制校验参数 `lease_fencing_epoch_min`。

## 执行约束

1. 每次选举成功由协调服务颁发严格递增的 `fencing_epoch`。
2. 存储分片持久化已接收的最大纪元号，若来包纪元低于 `lease_fencing_epoch_min` 或小于分片当前水位，立即以 `409 STALE_LEADER_EPOCH` 丢弃。
3. 严禁依赖本地系统时钟比较先后顺序，单调性由仲裁组状态机保障。

## 验收结果

在故障注入暂停旧主 18 秒的演练中，迟到写入被 100% 拒绝。标识 `ANCHOR_ALPHA_FENCE_R5C`。
