---
title: '多模块仓库变更范围精准触发（值班处置清单 #35）'
canonical_id: gamma-ops/035-ci-monorepo-diff-oncall-checklist-035.md
note_type: design
status: active
tags:
- cicd
- monorepo
- oncall-checklist
aliases:
- affected_graph 值班处置清单
- CI/CD r035
summary: 针对 ci-builder 的CI/CD场景，提供一线值班人员五分钟内可执行的定位顺序、降级开关与升级判断依据。
---

## 值班五分钟快查

1. 收到 `ci-builder` 告警后先核对近 `10` 分钟错误率是否突破 `6.3%` 以及 `dr-controller` 是否有同步波动。
2. 检查运行时配置 `affected_graph` 与 `merge_base_sha` 是否在近期变更中偏离基线（参考编号 `r035`）。
3. 若判定受公共库变更全跑或无效任务跳过影响，立即按应急开关收敛 `shared_lib_fanout` 并记录示例节点 `203.0.113.31` 状态快照。

## 升级条件

止血后若 p99 仍停留在 `289ms` 以上超过 `10` 分钟，升级至领域值班负责人协同排查门禁覆盖校验。
