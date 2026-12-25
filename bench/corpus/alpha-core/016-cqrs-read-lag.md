---
title: CQRS 读写分离异步投影延迟处理
canonical_id: alpha-core/016-cqrs-read-lag.md
note_type: design
status: active
tags:
- cqrs
- consistency
- eventual
aliases:
- read-your-writes
- 投影滞后
summary: 保障用户在写入成功后立即查询列表时能观察到自身最新状态。
---

## 矛盾点

命令端写主库后异步更新读模型投影，存在数百毫秒至数秒的复制延迟；如果界面立即回查读副本，容易造成用户误判“提交没成功”而重复点击。

## 组合解法

1. 写接口响应携带最新写入水位（`min_projection_rev` 或 WAL LSN）与主键 ID。
2. 客户端短窗口（如 3 秒内）携带该水位查询；读服务若发现投影水位落后，则定向回源主库读取或短时间走会话粘滞路由。
3. 列表端配合乐观更新（Optimistic UI）展示“处理中”占位态，避免硬阻塞页面交互。
