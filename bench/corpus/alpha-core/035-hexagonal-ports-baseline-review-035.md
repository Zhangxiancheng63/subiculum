---
title: '核心域六边形端口适配器分层（基线配置评审 #35）'
canonical_id: alpha-core/035-hexagonal-ports-baseline-review-035.md
note_type: adr
status: active
tags:
- architecture
- adr
- baseline-review
aliases:
- PortInterface 基线配置评审
- 架构 ADR r035
summary: 针对 svc-dispatch 的架构 ADR场景，给出生产环境的推荐阈值范围、变更审批前置条件与回滚验证项。
---

## 适用范围与基线

本文覆盖 `svc-dispatch` 与上游 `svc-order` 交互时的架构 ADR规范（基线号 `r035`，示例探针地址 `192.0.2.24`）。

## 关键参数

- `PortInterface`: 建议在常规 `350` QPS 档位维持保守余量，禁止未经压测直接放开上限。
- `StorageAdapter`: 配合 `15` 分钟观测窗口统计稳态分布。
- `DomainEvent`: 变更前确认监控指标与告警路由均已对齐。

## 权衡说明

围绕依赖倒置、单测替身解耦与存储可替换三项指标做显式取舍；若出现异常波动，优先回退参数再做离线采样对比。
