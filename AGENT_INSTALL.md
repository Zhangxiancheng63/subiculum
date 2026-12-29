# Subiculum Agent Installation Guide (`AGENT_INSTALL.md`)

> Zero-daemon setup guide for **Claude Code**, **Codex**, **Antigravity**, and any CLI/MCP coding agent. Read [`SKILL.md`](SKILL.md) (or [`SKILL.zh-CN.md`](SKILL.zh-CN.md)) for daily memory workflows.

## Safety Invariants

1. **No Docker / No WSL**: Subiculum runs natively on Python 3.12+ and local SQLite (`FTS5` + `sqlite-vec`).
2. **Keep Data Outside Client Config Dirs**: Default data path is `~/.subiculum/subiculum.db`. Subiculum refuses `data_dir`, `--db`, or backup paths inside `.claude`, `.codex`, or `.gemini`.
3. **Backup & Confirm Before Editing Client Configs**: Always create a backup copy and confirm with the user before adding MCP entries to existing client settings.
4. **Zero Secrets in Memory or Git**: Never store passwords, API keys, tokens, cookies, private keys, or real `device_secret` values in notes or repositories.

## 1. Install From Source (Alpha v0.2.0, Pre-PyPI)

PyPI publishing is pending; install directly from this repository for now:

```bash
# Recommended isolated CLI install with BGE semantic embeddings
git clone https://github.com/Zhangxiancheng63/subiculum.git
cd subiculum
uv tool install ".[embed]"

# Or ultra-light core (no fastembed/onnxruntime; only PyYAML, jieba, numpy, sqlite-vec)
uv tool install .

# Or using a repository virtualenv
python -m venv .venv
# Linux/macOS: source .venv/bin/activate
# Windows PowerShell: .\.venv\Scripts\Activate.ps1
pip install -e ".[embed]"
```

For multi-machine primary-replica sync (`subiculum serve`), install `.[all]` (includes both `embed` and `sync` extras):

```bash
uv tool install ".[all]"
```

## 2. Verify with `subiculum doctor`

No `config.toml` is required for single-machine use:

```bash
subiculum doctor --json
```

Verify that `"ok": true` (missing optional `fastembed` or `httpx`/`psutil` only sets `optional_embed_available` / `optional_sync_available` to `false` and does **not** fail core single-machine checks). With `.[embed]` installed, the first live `bge` search/write downloads `BAAI/bge-small-zh-v1.5` into the model cache; pass `--embedder fake` for quick offline pipeline smoke checks (never treat fake embeddings as real recall quality).

## 3. Connect Your Coding Agent (Zero-Daemon)

Choose either option:

- **Pure CLI (Zero Config, Zero Ports)**: Instruct your agent to follow [`SKILL.md`](SKILL.md) and call `subiculum search|read|write|conflicts|resolve|backup|import|export --json`. Pass `--db <path>` or set `SUBICULUM_DB` if you do not want the default `~/.subiculum/subiculum.db`.
- **Stdio MCP (`subiculum mcp-stdio`)**: Register `subiculum` as a stdio MCP server with args `["mcp-stdio"]` (optionally adding `["--db", "<path>"]`). It serves all 8 tools over stdin/stdout JSON-RPC 2.0 (including batch requests) with zero open TCP ports and zero background daemons.

*(Note: `subiculum mcp-stdio` and direct local write CLI commands require `role = "primary"`. On a replica node, connect clients to the replica HTTP MCP server so writes always pass through the `Outbox-First` queue.)*

## 4. Optional Multi-Machine Sync

If you need single-primary / read-replica synchronization over loopback or Tailnet (`100.64.0.0/10`), see [`docs/SYNC_SETUP.md`](docs/SYNC_SETUP.md).

## 5. Lossless Backup, Content Export & Clean Rollback

**Do NOT use `subiculum export` as a disaster-recovery backup.** `subiculum export` exports only a single project's flat Markdown/JSONL content and excludes other projects, revision history, `conflict_sets` / `conflict_members`, relation edges, and sync state (any `conflicted` row cannot be reconstructed on re-import and imports back as `active`).

To safely back up everything before uninstalling or upgrading:

1. **If running a replica node**, stop the replica service first so the snapshot pointer and outbox queue stay consistent at one point in time.
2. **Create a lossless online SQLite backup** (automatically resolves `current_replica.ptr` on replicas, verifies Subiculum core tables + `PRAGMA integrity_check`, and reports `role`, `epoch`, and `seq`):
   ```bash
   subiculum backup --to ./subiculum-full-backup.db --json
   # For an explicit config (primary or replica):
   subiculum backup --config ./config.local.toml --to ./subiculum-full-backup.db --json
   ```
   *(On a replica, also copy `current_replica.ptr`, `outbox.jsonl`, `local_overlay.json`, and `outbox.archive.jsonl` if present, from the same stopped state.)*
3. **Optional content export** (human-readable migration only, per project; refuses to overwrite the source DB or its `-wal`/`-shm` sidecars):
   ```bash
   subiculum export --project default --to ./subiculum-notes-md --format markdown --json
   ```
4. Restore the client config backup if you registered `subiculum mcp-stdio`.
5. Uninstall the CLI tool: `uv tool uninstall subiculum` (or remove `.venv`).
6. Keep `~/.subiculum` until you have tested opening and querying `subiculum-full-backup.db` in an isolated directory before removing original data.
