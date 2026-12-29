# Contributing to Subiculum

Thank you for helping improve Subiculum. This repository aims to stay reliable, auditable, and easy to run locally without Docker or external cloud services.

## Local Development Setup

```bash
python -m venv .venv
# Linux/macOS: source .venv/bin/activate
# Windows PowerShell: .\.venv\Scripts\Activate.ps1
pip install -e ".[dev,all]"
```

## Before Opening a Pull Request

1. Keep changes focused and minimal. Do not refactor unrelated modules or add speculative abstractions.
2. Never add real user data, private paths, Tailnet/LAN IPs (outside RFC 6598 example range `100.64.0.10`/`100.64.0.20`), credentials, or API keys.
3. Run the checks locally:

```bash
ruff check subiculum tests bench scripts
pytest tests/ -v
python bench/run_benchmark.py --quick --embedder fake
python scripts/security_gate.py --check-history
```

4. For retrieval or ranking changes, include ablation results comparing `FTS5-only`, `Vector-only`, `char_bigram`, `Naive RRF`, and `Hybrid` on a real or public dataset (never cite `--embedder fake` for recall quality).
5. For sync, snapshot, or conflict-handling changes, include regression tests covering crash recovery, idempotency, and stale-version CAS rejection.

## Code Style & Testing Conventions

- Python 3.12+ with full parameter and return type annotations on new public functions.
- Name tests after the invariant or behavior they verify (avoid internal review-round labels).
- Keep core single-node flows free of optional `subiculum[embed]` (`fastembed`) and `subiculum[sync]` (`httpx`, `psutil`) dependencies.

## License

By contributing, you agree that your contributions are licensed under the [Apache License 2.0](LICENSE).
