# Yoraito Core

Shared foundation for all Yoraito open-source finance tools.

## What is Yoraito Core?

Yoraito Core provides the common building blocks used across all Yoraito micro-solutions:

- **DuckDB + Parquet storage layer** — local-first data lake
- **MCP server framework** — expose tools as MCP
- **AI agent integration** — works with any model (local or cloud)
- **Evidence trail** — hash, lineage, audit
- **Skills (SKILL.md)** — workflow instructions for AI agents

## What is in the package today

| Module | Purpose |
|---|---|
| `yoraito_core.storage`, `yoraito_core.ledger` | Parquet snapshots per tenant and dataset, partitioned where it helps (the ledger by month, reports by parameters), queried with DuckDB, including SQL across datasets; trial balance diff. Tables: `general_ledger`, `trial_balance`, `master_data`, `budget`, `report_cells`, with `DECIMAL(18,4)` amounts and a `source_ref` on every row |
| `yoraito_core.secretstore` | OS keychain (macOS Keychain, Windows Credential Manager, Secret Service), splitting values Windows cannot hold in one entry |
| `yoraito_core.installkey`, `yoraito_core.localapi` | Per-install key and request guard for a tool's API on 127.0.0.1 (Host allowlist, Origin check, no CORS) |
| `yoraito_core.oauth` | OAuth `state`, PKCE, single-use pending logins, sealed token handoff |
| `yoraito_core.ratelimit` | Per-account client-side rate limiting |
| `yoraito_core.connectors.quickbooks` | QuickBooks Online: hosted and bring-your-own login, token vault, paged queries, change data capture. Pulls every name list and budgets, the general ledger by month (from QuickBooks' GeneralLedger report, with class, location, contact and currency), the P&L, balance sheet and cash flow by month, AR/AP aging and the trial balance |
| `yoraito_core.exchange` | The hosted token exchange for Yoraito's Intuit app (stateless; never sees ledger data) |
| `yoraito_core.mcp` | Scaffold for each tool's MCP server: the shared AI rules (numbers come from tools, never the model), a hash-chained audit log of every tool call, a client for the tool's local daemon, and `create_server`/`audited` (optional extra `yoraito-core[mcp]`). `SnapshotStore.sql_readonly` runs SQL from outside safely: one SELECT, no file access, a row limit and a timeout |

MCP, AI agent and evidence-pack modules come next. The design notes and the spike they came from are in `yoraito-sync/spike/SPIKE.md`.

## License

MIT

## Getting started

```bash
git clone https://github.com/YoraitoAI/yoraito-core.git
cd yoraito-core
uv sync
uv run pytest tests/test_storage.py
```

Requires Python 3.11 or later and [uv](https://docs.astral.sh/uv/).

## Contributing

See CONTRIBUTING.md for guidelines.
