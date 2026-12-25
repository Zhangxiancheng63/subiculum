---
title: 合作伙伴网关双向证书平滑热更
canonical_id: beta-api/013-mtls-cert-reload.md
note_type: runbook
status: active
tags:
- tls
- mtls
- gateway
aliases:
- certificate rotation
- TLS 热加载
summary: 规定双向 TLS 认证下新旧 CA 并行信任与无损重加载配置步骤。
---

## 常见疏漏

部分网关将信任链文件一次性读入内存，磁盘证书续签脚本覆盖文件后若未发送 reload 信号或未通过动态监听 API 推送，进程会持续校验证书旧副本直至过期断链。

## 操作准则

1. 续签流程必须绑定配置语法预检（`nginx -t` 等）与平滑热重载（`SIGHUP`），并在日志打印当前加载证书指纹与到期日。
2. 换发 CA 期间把新旧根证书拼接进同一 `ca_bundle.pem` 保持双轨兼容 30 天。
3. 监控指标 `tls_cert_remaining_seconds` 小于 14 天时发出工单、小于 3 天时升级电话告警。
