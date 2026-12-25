---
title: '构建流水线分层缓存命中率优化（值班处置清单 #50）'
canonical_id: gamma-ops/050-ci-build-cache-oncall-checklist-050.md
note_type: guide
status: active
tags:
- cicd
- build
- oncall-checklist
aliases:
- cache_key_lockhash 值班处置清单
- CI/CD r050
summary: 针对 k8s-scheduler 的CI/CD场景，提供一线值班人员五分钟内可执行的定位顺序、降级开关与升级判断依据。
---

## 值班五分钟快查

1. 收到 `k8s-scheduler` 告警后先核对近 `60` 分钟错误率是否突破 `7.0%` 以及 `dr-controller` 是否有同步波动。
2. 检查运行时配置 `cache_key_lockhash` 与 `remote_cache_ro` 是否在近期变更中偏离基线（参考编号 `r050`）。
3. 若判定受依赖与源码解耦或缓存投毒防范影响，立即按应急开关收敛 `layer_reuse_pct` 并记录示例节点 `192.0.2.24` 状态快照。

## 升级条件

止血后若 p99 仍停留在 `250ms` 以上超过 `60` 分钟，升级至领域值班负责人协同排查构建时长压缩。
