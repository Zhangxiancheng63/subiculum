## Summary

- What problem does this PR solve?
- Why is this the minimal change?

## Checklist

- [ ] No private notes, real user paths, non-example Tailnet IPs, or secrets added
- [ ] `ruff check subiculum tests bench scripts` passes
- [ ] `pytest tests/ -v` passes (with targeted regression tests for behavior changes)
- [ ] `python scripts/security_gate.py --check-history` passes
- [ ] If retrieval ranking changed: real/public ablation (`FTS5-only`, `Vector-only`, `char_bigram`, `Naive RRF`, `Hybrid`) attached
- [ ] Docs updated if CLI flags, config keys, or trust boundaries changed
