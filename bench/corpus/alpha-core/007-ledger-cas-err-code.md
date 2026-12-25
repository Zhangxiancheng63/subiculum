---
title: 账本修订号乐观并发校验规范
canonical_id: alpha-core/007-ledger-cas-err-code.md
note_type: design
status: active
tags:
- concurrency
- cas
- ledger
aliases:
- optimistic locking
- compare-and-swap
summary: 定义多节点并发更新同一账本记录时的修订号比对与冲突返回契约。
---

## 写入协议

所有针对 `ledger_entries` 的状态跃迁必须携带客户端读取到的 `expected_rev`，SQL 采用原子条件更新：

```sql
UPDATE ledger_entries
SET balance_minor = ?, status = ?, entry_rev = entry_rev + 1
WHERE entry_id = ? AND entry_rev = ?;
```

若 `rowcount == 0`，服务端拒绝静默覆盖并明确返回 `ERR_LEDGER_REV_CONFLICT_4120` 以及当前最新版本号。

## 客户端退避

调用方收到 `ERR_LEDGER_REV_CONFLICT_4120` 后重新拉取权威快照、重算业务不变量，并采用 `base=25ms, cap=400ms` 的 Full Jitter 退避重试，最多 4 次。标号 `ANCHOR_ALPHA_CAS4120_H6F`。
