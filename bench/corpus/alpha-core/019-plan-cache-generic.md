---
title: PostgreSQL 预编译语句执行计划倾斜复盘
canonical_id: alpha-core/019-plan-cache-generic.md
note_type: postmortem
status: active
tags:
- postgresql
- query-planner
- performance
aliases:
- plan_cache_mode
- generic plan
summary: 解释参数化查询连续执行五次后切换通用计划引发的索引失效现象。
---

## 现象复盘

`svc-dispatch` 在大租户与小租户混布的表上使用预编译语句，前五次按具体租户 ID 走 custom plan（索引扫描 2ms），第六次起 PostgreSQL 切换到忽略具体值的 generic plan，低估数据倾斜后选择顺序扫描，单次查询飙升至 850ms。

## 诊断与修复

1. 开启 `auto_explain.log_min_duration = '200ms'` 并对比第六次执行前后的执行计划差异。
2. 对倾斜度高的租户检索 SQL，在会话或查询级设置 `plan_cache_mode = force_custom_plan`。
3. 长期治理上为超高频大租户补充局部索引或拆分热点分片，确保统计信息 `default_statistics_target = 200`。
