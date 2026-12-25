---
title: 熔断器半开探测放量参数调优
canonical_id: beta-api/004-cb-half-open-probes.md
note_type: guide
status: active
tags:
- circuit-breaker
- resilience
- gateway
aliases:
- half-open state
- 熔断恢复
summary: 防止故障上游刚进入半开试探期便被过量探测流量再次打垮。
---

## 调优背景

`gw-partner` 对慢上游熔断冷却 30 秒后转入 `HALF_OPEN`，因 `breaker_half_open_max_calls` 被误配为 `100`，瞬间放行过多并发探测请求导致上游尚未完成预热便再度超时跳闸。

## 推荐基线

```yaml
failure_rate_threshold: 0.40
minimum_number_of_calls: 30
wait_duration_in_open_state_ms: 30000
breaker_half_open_max_calls: 5
```

只有连续探测样本错误率低于 10% 时才允许切回 `CLOSED` 并按慢启动斜率恢复流量。锚点 `ANCHOR_BETA_CBOPEN_N4K`。
