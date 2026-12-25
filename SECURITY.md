# Security Policy

## Supported Versions

| Version | Status |
|---|---|
| `0.1.x` (Alpha, pre-PyPI) | Best-effort security fixes on `main` |

## Reporting a Vulnerability

Please do **not** open a public GitHub issue for suspected security vulnerabilities.

Use GitHub's private vulnerability reporting (Security Advisories) on the repository once published, or contact the maintainer privately before disclosing details publicly. Include:

- Affected commit or version
- Threat model assumptions violated (for example: loopback bypass, cross-project leak, snapshot verification bypass, or replay nonce failure)
- Minimal reproduction steps using synthetic data only

## Explicit Trust Model & Non-Goals

Subiculum `0.1.0` is designed for **single-user, multi-project, multi-device** local workspaces. It is **not** a multi-user SaaS server for mutually untrusted users sharing one OS account or HTTP endpoint.

What Subiculum enforces today:
- Hard SQLite `project_id` scoping, composite foreign keys, `CHECK` constraints, and `INSERT`/`UPDATE` triggers blocking cross-project relation edges.
- Authorized subset snapshot rebuilding for read-only replicas (re-indexing only authorized projects and verifying disk contents).
- Loopback-only HTTP MCP with `Host`/`Origin` validation, plus optional Tailnet (`100.64.0.0/10`) HMAC-SHA256 sync auth with persistent SQLite replay nonces.
- Boundary tag escaping (`<subiculum-untrusted-memory>`) in `context_hook` to reduce accidental forged-tag confusion.

What Subiculum does **not** guarantee:
- OS-account or container isolation if untrusted local processes share your user permissions.
- Complete immunity to indirect prompt injection inside stored note bodies; agents consuming memory must still enforce confirmation and permission gates on sensitive actions.
- Encryption at rest of the SQLite database file itself (use OS disk encryption and offline encrypted backups).
