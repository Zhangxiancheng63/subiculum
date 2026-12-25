---
title: 读多写少场景下读写锁饥饿消除
canonical_id: alpha-core/022-rwlock-starvation.md
note_type: guide
status: active
tags:
- concurrency
- locking
- latency
aliases:
- fair rwlock
- 写饥饿
summary: 避免持续到达的读请求无限抢占导致写线程长时间无法进入临界区。
---

## 现象描述

规则引擎在每秒数千次配置读取下采用读优先共享锁，后台热更新配置尝试获取写锁时等待超过十余秒，最终造成规则长时间未生效。

## 改进手段

- 替换为写优先或公平队列型读写锁（FIFO waiter queue）：一旦有写者排队，后续新来的读者必须排在写者之后，确保写者可在有限时间内取得独占权。
- 对于体积小于 1MB 的只读快照配置，优先使用 **Copy-on-Write + 原子指针交换（RCU 思路）**，让读路径彻底无锁、写路径离线构造新版本。
