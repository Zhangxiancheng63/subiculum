---
title: 'JWT 声明时间窗口容差设置（值班处置清单 #31）'
canonical_id: beta-api/031-oidc-clock-leeway-oncall-checklist-031.md
note_type: reference
status: active
tags:
- oidc
- jwt
- oncall-checklist
aliases:
- clock_skew_leeway_s 值班处置清单
- OAuth2与OIDC r031
summary: 针对 api-facade 的OAuth2与OIDC场景，提供一线值班人员五分钟内可执行的定位顺序、降级开关与升级判断依据。
---

## 值班五分钟快查

1. 收到 `api-facade` 告警后先核对近 `30` 分钟错误率是否突破 `4.0%` 以及 `gw-partner` 是否有同步波动。
2. 检查运行时配置 `clock_skew_leeway_s` 与 `exp_nbf_iat` 是否在近期变更中偏离基线（参考编号 `r031`）。
3. 若判定受跨机房时钟差或短有效期约束影响，立即按应急开关收敛 `MAX_TTL_SECONDS` 并记录示例节点 `192.0.2.10` 状态快照。

## 升级条件

止血后若 p99 仍停留在 `856ms` 以上超过 `30` 分钟，升级至领域值班负责人协同排查防重放窗口。
