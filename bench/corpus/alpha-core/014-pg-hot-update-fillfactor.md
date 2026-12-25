---
title: PostgreSQL HOT 更新链与表填充因子调优
canonical_id: alpha-core/014-pg-hot-update-fillfactor.md
note_type: guide
status: active
tags:
- postgresql
- storage
- tuning
aliases:
- fillfactor
- table bloat
summary: 通过预留数据页空闲比例激活同页堆元组更新，抑制频繁变更表的索引膨胀。
---

## 底层原因

PostgreSQL 采用 MVCC 多版本存储，每次 `UPDATE` 都会写入新行版本。当数据页默认 `fillfactor=100` 毫无余量时，新版本被迫跨页存放，无法触发 Heap-Only Tuple（HOT）优化，进而连带往所有二级索引追加冗余项。

## 调优动作

- 将高频更新且不修改索引列的计数器/状态表调整为 `ALTER TABLE job_state SET (fillfactor = 70);`。
- 配套更积极的 `autovacuum_vacuum_scale_factor = 0.02`，及时回收同页死元组供后续更新复用。
- 对已膨胀表低峰期采用在线重整工具重建物理页，并观测 `pg_stat_user_tables.n_tup_hot_upd / n_tup_upd` 命中率是否升至 80% 以上。
