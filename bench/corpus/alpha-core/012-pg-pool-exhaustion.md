---
title: 连接池长事务占用与泄漏回收策略
canonical_id: alpha-core/012-pg-pool-exhaustion.md
note_type: troubleshooting
status: active
tags:
- connection-pool
- postgresql
- diagnostics
aliases:
- 连接池打满
- connection leak
summary: 排查应用层未归还连接或慢外部调用挂起连接导致的池耗尽假死。
---

## 症状判断

主机计算资源充裕而业务线程全阻塞在 `pool.acquire()` 超时，通常说明活跃连接被异常分支遗忘未关闭，或少数慢查询长期霸占槽位无法归还。

## 定位手法

- 在连接池启用借出堆栈采样与 `max_lifetime = 1800s`、`leak_detection_threshold = 10s`。
- 检查异步任务被取消（CancelledError）或异常分支是否绕过了 `finally: conn.close()`。
- 通过 `pg_stat_activity` 按 `state` 与 `backend_xid` 分布区分真实慢 SQL 与纯应用侧泄漏。

## 预防措施

严禁跨 `await http_client.post(...)` 持有数据库连接，并按读写分离配置独立池上限，避免报表查询饿死核心交易路径。
