---
title: 制品签名与可复现构建流水线
canonical_id: gamma-ops/013-supply-chain-sbom.md
note_type: guide
status: active
tags:
- cicd
- security
- sbom
aliases:
- attestation
- 供应链安全
summary: 通过锁依赖哈希、输出物料清单与签发构建溯源证明保障发布制品可信。
---

## 核心环节

1. **锁文件构建**：禁止未锁哈希的浮动依赖解析，构建步骤使用只读隔离环境与固定基础镜像 digest。
2. **SBOM 输出**：打包阶段自动生成 CycloneDX / SPDX 格式软件物料清单，扫描高危漏洞并随制品一同归档。
3. **溯源签名**：使用短期身份凭证对制品哈希与构建元数据签发 provenance attestation，生产部署准入控制器验签失败一律拒绝拉起。
