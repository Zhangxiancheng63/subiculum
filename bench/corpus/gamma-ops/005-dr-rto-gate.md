---
title: 灾备演练恢复校验阻断处理手册
canonical_id: gamma-ops/005-dr-rto-gate.md
note_type: runbook
status: active
tags:
- disaster-recovery
- backup
- verification
aliases:
- backup checksum
- 冷备恢复
summary: 规范冷备快照恢复后摘要不一致时的止损隔离与重拉步骤。
---

## 阻断机制

`dr-controller` 在沙箱完成备份解包后会逐文件比对清单中的 SHA-256 哈希；任一分块不匹配即触发 `DR_DRILL_CHECKSUM_FAIL_8802` 并终止切换流程，绝不把损坏快照推向流量。

## 排查清单

1. 核查对象存储分片下载是否出现截断或未校验 `Content-Length`。
2. 对比源端上传 manifest 的快照 `(epoch, seq)` 与归档时间点，排查跨日清理任务误删中间增量文件。
3. 回退选取上一份已验证通过的历史基线，并补录故障工单要求 24 小时内重跑恢复校验。锚点 `ANCHOR_GAMMA_DR8802_U4Z`。
