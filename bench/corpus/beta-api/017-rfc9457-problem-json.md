---
title: 统一错误响应体与客户端契约治理
canonical_id: beta-api/017-rfc9457-problem-json.md
note_type: reference
status: active
tags:
- rest
- error-handling
- rfc9457
aliases:
- problem+json
- 错误码规范
summary: 采用标准媒体类型与机器可读字段替代五花八门的自定义错误 JSON。
---

## 响应格式

所有 4xx 与 5xx 响应返回 `Content-Type: application/problem+json`：

```json
{
  "type": "https://errors.example.com/quota-exceeded",
  "title": "Tenant quota exceeded",
  "status": 429,
  "detail": "Monthly call allowance reached",
  "instance": "/v2/orders/sync",
  "trace_id": "00-4bf92f3577b34da6a3ce929d0e0e4736-00"
}
```

## 约束要求

- `detail` 面向排障者简洁准确，绝不泄漏 SQL 原文、内部堆栈、密钥片段或本地绝对路径。
- 业务分支判断依赖稳定的 `type` 或扩展 `code` 字段，不得解析人类可读文案做正则匹配。
