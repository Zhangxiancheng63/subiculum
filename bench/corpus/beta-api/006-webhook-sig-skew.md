---
title: 出站回调签名验签与时钟偏移容限
canonical_id: beta-api/006-webhook-sig-skew.md
note_type: reference
status: active
tags:
- webhook
- hmac
- security
aliases:
- callback signature
- 防重放时间窗
summary: 规范合作伙伴接收 HMAC 回调时的时间戳校验与容忍漂移上限。
---

## 签名规范

发送方以 `HMAC-SHA256(secret, timestamp + "." + raw_body)` 计算摘要，并通过 `X-Hook-Signature` 与 `X-Hook-Timestamp` 下发；接收方校验策略受 `X-Hook-Timestamp-Skew-Max` 控制（默认 `300` 秒）。

## 常见误报排查

- 接收端服务器未启用 NTP 校时，时钟快或慢超过 5 分钟导致合法回调被成批丢弃。
- 反序列化后再重新 `JSON.stringify` 会改变空格与键序导致验签失败，必须对原始字节流计算 HMAC。
- 比较摘要必须使用恒定时间函数 `hmac.compare_digest`。编号 `ANCHOR_BETA_HOOKSKW_D6S`。
