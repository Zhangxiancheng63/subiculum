---
title: API 契约演进向后兼容审查清单
canonical_id: beta-api/021-openapi-breaking-compat.md
note_type: guide
status: active
tags:
- openapi
- contract
- governance
aliases:
- breaking change
- 契约门禁
summary: 在 CI 合并前拦截破坏老版本客户端解析的反序列化兼容变更。
---

## 高危变更清单

- 删除字段、修改字段类型、重命名 JSON 键或把可选参数提升为必填（`required`）。
- 收紧校验约束（如缩小字符串最大长度或收窄数值区间）。
- 在响应中向强类型客户端使用的 `enum` 添加新取值而未提前约定兜底未知枚举分支。

## 流水线门禁

在 PR 阶段执行契约差异比对，发现破坏性改动必须升级主版本号（如 `/v2/`）或经过兼容过渡期评审；文档示例与生成 SDK 同步校验。
