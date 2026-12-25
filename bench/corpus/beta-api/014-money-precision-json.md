---
title: 对外契约金额字段序列化规范
canonical_id: beta-api/014-money-precision-json.md
note_type: reference
status: active
tags:
- api-contract
- json
- finance
aliases:
- floating point
- decimal string
summary: 禁止以 IEEE-754 浮点数传输货币金额，消除跨语言解析精度漂移。
---

## 失真来源

JSON 数值在 JavaScript 等客户端中默认按双精度浮点解析，`0.1 + 0.2` 会产生 `0.30000000000000004`，且超过 `2^53 - 1` 的大额整型也会丢失末位精度。

## 契约标准

- 所有金额字段统一采用 **最小货币单位整数 + 币种代码**（如 `amount_minor: "12990"`, `currency: "CNY"`），或带固定小数位的十进制字符串（`"129.90"`）。
- 服务端计算全程使用 `Decimal` 或定点整数，严禁出现 `float` 参与加减乘除。
- 涉及舍入策略时在接口文档显式注明采用 `ROUND_HALF_EVEN` 或向下截断。
