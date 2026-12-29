# Optional Multi-Machine Primary-Replica Sync (`subiculum[sync]`)

> **Single-machine users do not need this guide.** Default `subiculum` runs entirely locally with zero background daemons, zero open TCP ports, and zero network dependencies after the first embedding model download (or pass `--embedder fake` for offline smoke checks) via CLI or `subiculum mcp-stdio`.

Install the optional sync extra alongside `embed` (using `.[all]`) when you want multiple workstations or offline laptops to share one single-primary memory store over loopback or a private mesh VPN (such as Tailscale / WireGuard):

```bash
# From cloned repository root (PyPI publishing is pending):
uv tool install ".[all]"
# or in a virtual environment:
pip install ".[all]"
```

This adds `fastembed` (semantic embeddings), `httpx` (replica transport), and `psutil` (runtime telemetry) so `subiculum serve --role primary|replica` can run. (Use `.[sync]` alone only if you explicitly configure `embedding_model = "fake"` for isolated smoke tests.)

---

## Architecture Overview

```text
  Workstation A (Primary)                     Workstation B (Replica)
  +-----------------------------+             +-----------------------------+
  | Agent -> 127.0.0.1:18765    |             | Agent -> 127.0.0.1:18765    |
  | (MCP Streamable HTTP)       |             | (MCP Streamable HTTP)       |
  |                             |             |                             |
  | Sync Server                 |  Tailnet    | Sync Client + Outbox-First  |
  | 100.64.0.10:18766           |<----------->| local overlay + snapshot    |
  | HMAC-SHA256 + SQLite Nonces |  (100.64/10)| atomic pointer swap         |
  +-----------------------------+             +-----------------------------+
```

- **Single-primary writer**: Only the `primary` node advances `(epoch, seq)` in `sync_log`.
- **Offline-capable replica**: Writes queue locally in `outbox.jsonl` and appear immediately via the read-your-own-writes overlay; when the primary is reachable, operations replay idempotently by `op_id`.
- **Immutable snapshots**: Full catch-up transfers `VACUUM INTO` SQLite snapshots verified by SHA-256 and swapped atomically with reference-counted reader drain (safe on Windows, macOS, and Linux).
- **Explicit conflicts**: Concurrent edits to the same atom against a stale `base_atom_rev` create an explicit open conflict set (`conflict_sets` / `conflict_members`) resolved later with CAS (`expected_conflict_version`).

---

## Security Boundaries (Enforced by Code)

1. **Loopback-only MCP endpoint**: `mcp_host` must be a literal loopback IP (`127.0.0.1` or `::1`). The HTTP server rejects missing or non-loopback `Host` headers to mitigate DNS rebinding attacks.
2. **Private Tailnet binding for sync**: `sync_host` accepts loopback or RFC 6598 CGNAT IPv4 addresses in `100.64.0.0/10` (for example `100.64.0.10` on primary and `100.64.0.20` on replica — replace with your own mesh addresses inside your local private config, never commit them).
3. **Strong shared secrets (`>= 24` chars)**: Non-loopback sync bindings refuse empty, placeholder (`${...}`), or weak default secrets. Provide secrets via environment variables referenced in `config.local.toml` (for example `${SUBICULUM_DEVICE_SECRET}` and `${SUBICULUM_PEER_REPLICA_SECRET}`) and store them outside Git with restricted permissions (`chmod 600` on Linux/macOS).
4. **HMAC-SHA256 + persistent replay protection**: Every `/sync` and `/replay` request signs:
   `{device_id}\n{timestamp}\n{nonce}\n{METHOD}\n{path}\n{body_sha256}`
   using headers `X-Subiculum-Device-Id`, `X-Subiculum-Timestamp`, `X-Subiculum-Nonce`, and `X-Subiculum-Signature`.
   With `require_hmac_nonce = true`:
   - Clock skew is bounded to `+/- 300s`.
   - Seen nonces are persisted in SQLite (`replay_nonces`) so replays are rejected even across server restarts.
   - The bounded nonce cache (16,384 active entries) fails closed (`503 ERR_NONCE_CACHE_FULL`) rather than evicting still-valid nonces.
5. **Project-level peer authorization**: Under `[peers.<device_id>]`, restrict `authorized_projects` to the exact spaces that peer is permitted to read or write. Never grant `client` tier projects to untrusted devices.
6. **Runtime path isolation**: `data_dir` must live outside client config directories (`.claude`, `.codex`, `.gemini`) and outside any directory listed in `SUBICULUM_FORBIDDEN_ROOTS`.

---

## Step-by-Step Setup

### 1. Copy and Edit `config.example.toml`

Keep your real config out of any Git repository (for example under `~/.subiculum/config.local.toml` or `/etc/subiculum/config.local.toml`):

```toml
# Primary example (replace 100.64.0.10 with your primary node's mesh IP)
role = "primary"
deployment_mode = "production"
device_id = "node-primary"
device_secret = "${SUBICULUM_DEVICE_SECRET}"

data_dir = "./data/primary"          # Or an absolute path outside Git and client dirs (not literal ~)
mcp_host = "127.0.0.1"
mcp_port = 18765
sync_host = "100.64.0.10"
sync_port = 18766
require_hmac_nonce = true

embedding_model = "BAAI/bge-small-zh-v1.5"
embedding_dim = 512
hook_timeout_ms = 150
sync_interval_s = 0.4

[projects.personal]
boundary_tier = "personal"

[peers.node-replica]
device_secret = "${SUBICULUM_PEER_REPLICA_SECRET}"
authorized_projects = ["personal"]
```

On the **replica** node, set `role = "replica"`, `device_id = "node-replica"`, `sync_host = "127.0.0.1"` (replicas pull outbound and do not need to expose a sync port), and add:

```toml
primary_sync_url = "http://100.64.0.10:18766"
```

#### Secret Pairing Matrix (Avoid 401 HMAC Errors)

| Node / Config Key | Env Var Example | Pairing Requirement |
|---|---|---|
| Primary `device_secret` | `SUBICULUM_DEVICE_SECRET` | Primary's own identity key; **must differ** from every peer secret |
| Primary `[peers.node-replica].device_secret` | `SUBICULUM_PEER_REPLICA_SECRET` | Per-replica shared HMAC key (**unique** per peer, `>= 24` chars on Tailnet) |
| Replica `node-replica` `device_secret` | `SUBICULUM_PEER_REPLICA_SECRET` | **Must match** the exact value under Primary `[peers.node-replica].device_secret` |
| Replica `node-laptop` `device_secret` | `SUBICULUM_PEER_LAPTOP_SECRET` | Pair with Primary `[peers.node-laptop].device_secret`; never reuse `node-replica`'s key |

`validate_config()` rejects duplicate secrets across the primary and its peers when `sync_host` is a non-loopback Tailnet address. Keep each node's secrets in its own local env file (`chmod 600` on Linux/macOS, user-restricted ACL on Windows).

### 2. Generate High-Entropy Secrets

Generate at least 24+ characters (32 random bytes hex = 64 chars recommended) and export via environment variables or a `chmod 600` env file:

```bash
python -c "import secrets; print(secrets.token_hex(32))"
```

### 3. Validate and Start

Set `NO_PROXY=127.0.0.1,localhost,100.64.0.0/10` so HTTP proxies never intercept loopback or mesh traffic, then verify and start:

```bash
subiculum doctor --config ~/.subiculum/config.local.toml --json
subiculum serve --role primary --config ~/.subiculum/config.local.toml
```

On the replica node:

```bash
subiculum doctor --config ~/.subiculum/config.local.toml --json
subiculum serve --role replica --config ~/.subiculum/config.local.toml
```

Check health anytime (read-only, zero memory content emitted):

```bash
subiculum status --config ~/.subiculum/config.local.toml --json
```

---

## Persistent Background Service Examples

- **Linux (`systemd`)**: Copy and adapt [`scripts/ops/linux/subiculum.service`](../scripts/ops/linux/subiculum.service). Notice it sets `PYTHONUTF8=1`, `NO_PROXY=127.0.0.1,localhost,100.64.0.0/10`, and documents `EnvironmentFile=/etc/subiculum/subiculum.env` (`chmod 600`) for secret injection.
- **Windows (Scheduled Task)**: Use the PowerShell scripts under [`scripts/ops/windows/`](../scripts/ops/windows/):
  - `start-subiculum.ps1 -Role primary|replica -ConfigPath <cfg> -PythonExe <py> -RepoRoot <repo>` (validates config, checks port collisions, registers a Normal-priority logon task, waits for `/ready == 200`).
  - `status-subiculum.ps1` (reports process priority, sampled CPU, `/health`, `/ready`, `/metrics`, and `subiculum status --json`).
  - `stop-subiculum.ps1` (stops verified PIDs using strict metadata checks; to take a lossless backup beforehand, run `subiculum backup --to <file.db>` and copy `outbox.jsonl`/`local_overlay.json` if running a replica).

---

## Operational Notes

- **First run model cache**: FastEmbed downloads `BAAI/bge-small-zh-v1.5` into `<data_dir>/model-cache` on first run unless pre-populated for offline environments.
- **Epoch bump after primary recovery**: If a primary is rebuilt or restored from backup and history diverges, run `subiculum bump-epoch --config ~/.subiculum/config.local.toml --reason "<reason>"` on the primary so replicas safely re-baseline via immutable snapshot instead of mixing logs.
- **Split-brain guard**: Never run two `primary` processes against separate SQLite databases for the same peer set. Both `start-subiculum.ps1` and port binding refuse duplicate listeners on the same host.
