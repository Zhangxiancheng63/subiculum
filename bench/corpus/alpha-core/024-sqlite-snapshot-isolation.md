---
title: ADR-028 本地库一致快照导出与校验
canonical_id: alpha-core/024-sqlite-snapshot-isolation.md
note_type: adr
status: active
tags:
- sqlite
- backup
- snapshot
aliases:
- VACUUM INTO
- 一致性备份
summary: 利用事务级紧凑导出与原子替换在不中断读取的情况下生成可校验副本。
---

## 禁用做法

严禁直接对活跃运行中的 SQLite 文件执行操作系统文件拷贝：若忽略 `-wal` 侧车或拷贝跨越写页边界，目标副本极大概率损坏且无法通过完整性校验。

## 标准方案

1. 调用 `VACUUM INTO '<tmp_file>'` 生成与当前读视图完全一致且已完成紧凑整理的单文件快照。
2. 计算临时文件流式 SHA-256 摘要，必要时以只读模式执行 `PRAGMA quick_check;` 核验页结构完好。
3. 将临时文件原子重命名替换目标指针文件，下游读取侧采用 `mode=ro&immutable=1` 打开，零侧车污染。
