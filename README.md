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
| `yoraito_core.storage`, `yoraito_core.ledger` | Parquet snapshots per tenant and dataset, partitioned where it helps (the ledger by month, reports by parameters), queried with DuckDB, including SQL across datasets; trial balance diff. Tables: `general_ledger`, `trial_balance`, `master_data`, `documents`, `budget`, `report_cells`, with `DECIMAL(18,4)` amounts and a `source_ref` on every row |
| `yoraito_core.secretstore` | OS keychain (macOS Keychain, Windows Credential Manager, Secret Service), splitting values Windows cannot hold in one entry |
| `yoraito_core.installkey`, `yoraito_core.localapi` | Per-install key and request guard for a tool's API on 127.0.0.1 (Host allowlist, Origin check, no CORS) |
| `yoraito_core.oauth` | OAuth `state`, PKCE, single-use pending logins, sealed token handoff |
| `yoraito_core.ratelimit` | Per-account client-side rate limiting |
| `yoraito_core.connectors.quickbooks` | QuickBooks Online: hosted and bring-your-own login, token vault, paged queries, change data capture. Pulls every name list and budgets, the general ledger by month (from QuickBooks' GeneralLedger report, with class, location, contact and currency), the P&L, balance sheet and cash flow by month, AR/AP aging and the trial balance |
| `yoraito_core.connectors.xero` | Xero: PKCE login (no client secret, so no hosted exchange), client within Xero's per-organisation limits (60 a minute, 1,000 or 5,000 a day), master data, budgets, P&L and balance sheet by month, trial balance, AR/AP aging from open invoices, and the ledger from Journals where Xero allows it (Advanced tier) |
| `yoraito_core.connectors.zoho` | Zoho Books: login at the user's data centre (US, EU, India, Australia, ...), read-only scopes, client within Zoho's limits (100 a minute per organisation; 1,000 to 10,000 a day by plan), master data, the ledger from every account's transactions, and the trial balance, P&L and balance sheet by month computed from it (Zoho's API has no report endpoints), AR/AP aging summary and detail from open invoices and bills. Accrual basis; no budgets in Zoho's API |
| `yoraito_core.connectors.sage` | Sage Accounting (Business Cloud Accounting, API v3.1; UK, Ireland, US, Canada, Spain, France): bring-your-own app with its client secret in the keychain, read-only scope, tokens per login with 31-day rotating refresh tokens, a business chosen per company (`X-Business`, checked on every response). Master data, the ledger from ledger entries joined to their transactions, and the trial balance, P&L and balance sheet by month computed from it; where Sage's own trial balance exists (UK, Ireland, Canada) it is stored and the ledger tied out against it. AR/AP aging summary and detail from open sales and purchase invoices; change tracking from `updated_or_created_since`. The business's own basis (accrual or cash); no budgets in Sage's API |
| `yoraito_core.connectors.netsuite` | Oracle NetSuite: OAuth 2.0 with PKCE as a public client (no client secret, so no hosted exchange; a bring-your-own confidential client also works) at the account's own domains, rotating refresh tokens in the keychain. Reads everything with SuiteQL over REST, paged within the 100,000-row cap and at most two requests in flight per account (the concurrency pool is shared with the account's other integrations). With OneWorld each subsidiary is its own tenant in its own base currency. Master data, the ledger from `TransactionAccountingLine` (primary accounting book), the trial balance, P&L and balance sheet by month computed from it, AR/AP aging from open invoices and bills, and change tracking from `lastmodifieddate` plus per-month totals (which catch deletions). Accrual basis; budgets not yet pulled |
| `yoraito_core.connectors.tally` | TallyPrime on the user's own PC: XML over HTTP to TallyPrime's port (9000 by default), no login, one request at a time. The open company's settings (books beginning, financial year), groups classified through Tally's predefined groups, ledgers with opening balances and GSTIN, parties as contacts, stock items, the ledger from the Day Book a month at a time (accounting vouchers only), and the trial balance, P&L and balance sheet by month computed from opening balances plus the ledger, checked against Tally's own closing balances. AR/AP aging from party balances (first in, first out). Accrual basis; closing stock valuation and budgets not pulled |
| `yoraito_core.connectors.base` | The `Connector` interface every accounting system implements |
| `yoraito_core.exchange` | The hosted token exchange for Yoraito's Intuit app (stateless; never sees ledger data). Container and deploy script in `deploy/exchange/` |
| `yoraito_core.consolidation` | Multi-company consolidation: a group of member companies (any connector) under its own tenant, a standard chart (a 36-account default or a validated custom one), one mapping rule per member account with deterministic suggestions (account type per source system, then name and code) that people confirm, closing and average exchange rates, manual elimination entries, and the consolidated trial balance (with CTA and drill-down to every member account), P&L by month and balance sheet as `report_cells` |
| `yoraito_core.mcp` | Scaffold for each tool's MCP server: the shared AI rules (numbers come from tools, never the model), a hash-chained audit log of every tool call, a client for the tool's local daemon, and `create_server`/`audited` (optional extra `yoraito-core[mcp]`). `SnapshotStore.sql_readonly` runs SQL from outside safely: one SELECT, no file access, a row limit and a timeout |

MCP, AI agent and evidence-pack modules come next. The design notes and the spike they came from are in `yoraito-sync/spike/SPIKE.md`.

## Multi-company consolidation

`yoraito_core.consolidation` turns several synced companies into one set of figures. The setup lives in a group tenant (`group-<slug>`) as snapshot datasets, so every change has history:

| Dataset | Holds |
|---|---|
| `consolidation_group` | Name, reporting currency, fiscal year start, chart in use; one row per member company |
| `standard_chart` | The standard chart: code, name, section (which fixes classification and report position), role (`cta`, `retained_earnings`, `section_default`), keywords for suggestions |
| `coa_mapping` | One rule per member account: standard code, `suggested` or `confirmed`, confidence, reason, `confirmed_by`/`confirmed_at`, cross-classification override |
| `fx_rates` | Closing rates at a date and average rates for a period, entered by a person |
| `eliminations` | Manual elimination entries in the reporting currency, balanced, by standard code |
| `consolidation_detail` | Every amount behind each consolidated trial balance line |

The rules, in short:

- Suggestions are deterministic: the account type (QuickBooks, Xero and Zoho each have their own names) picks the section, then name keywords, name similarity and account code pick the account. Each comes with a confidence and the reason. A suggestion run never changes an existing rule; it only adds rules for new accounts.
- Mapping an account across classifications (an asset to a revenue code) needs an explicit override.
- Consolidation uses confirmed rules and refuses to run while an account with a balance is unmapped or only suggested (`include_suggested=True` gives a preview).
- Members in another currency: balance-sheet lines at the closing rate, P&L lines at the average rate for their period (fiscal year to date in the trial balance, each month in the P&L by month). The difference goes to the CTA account in equity, per member. A missing rate stops the run and names every rate needed.
- Eliminations are entered by hand and shown in their own column. Automatic intercompany matching is not done.
- Not covered yet: historical rates for equity (equity is translated at the closing rate, so the CTA holds this year's average-versus-closing difference), minority interests, and members whose fiscal year differs from the group's.
- The consolidated trial balance, P&L by month and balance sheet are written to the group tenant's `trial_balance` and `report_cells` with `source_system` `consolidation`, in the same row layout as the connectors' reports.

```python
from datetime import date
from decimal import Decimal

from yoraito_core import consolidation as c

group = c.create_group(store, "Acme", [("qbo-123", "Acme US"), ("xero-abc", "Acme UK")], "USD",
                       created_by="controller")
c.suggest_mappings(store, group.group_id)
c.confirm_rules(store, group.group_id, confirmed_by="controller", min_confidence=0.9)
c.set_rule(store, group.group_id, "xero-abc", "<AccountID>", "6900", confirmed_by="controller")
print(c.validate_mapping(store, group.group_id, date(2026, 3, 31)).summary())
c.set_fx_rates(store, group.group_id, [
    c.FxRate("GBP", "USD", c.CLOSING, date(2026, 3, 31), Decimal("1.27")),
    c.FxRate("GBP", "USD", c.AVERAGE, date(2026, 3, 31), Decimal("1.26"), start_date=date(2026, 1, 1)),
    # ... and one average rate per month for the P&L by month
], entered_by="controller")
c.write_consolidation(store, group.group_id, date(2026, 1, 1), date(2026, 3, 31))
```

## License

AGPL-3.0-only. See [LICENSE](LICENSE).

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

## Evidence, sign-off and matching

Three primitives every tool was reimplementing:

- **`yoraito_core.evidence`**: a hash-chained manifest, a ZIP pack with the source files, links between
  a record and its support, an optional HMAC signature, and a `verify.py` that runs offline.
- **`yoraito_core.signoff`**: an append-only decision ledger with stage fingerprints, separation of
  duties, a role floor and a recorded override for a manager.
- **`yoraito_core.matching`**: exact, amount-date, fuzzy and split matching, with opt-in date-variance
  and composite passes, and a reason on every match. `matching_table` builds records from plain rows.
- **`yoraito_core.matching_fields`**: match by named fields with per-field getters and scorers, for shapes
  that are not an amount and a date.
- **`yoraito_core.matching_verdict`**: check that a row marked matched carries data from both sides.
- **`yoraito_core.staleness`**: compare an approved set and its fingerprints with the current set.
- **`yoraito_core.audit`**: deterministic checks on rows (range, pattern, duplicates, completeness,
  dates, sums) with reject and flag severities, plus a silent-zero detector.
- **`yoraito_core.skill_policy`**: parse a skill's markdown into classification rules, actions, validation
  rules and an output schema. `yoraito_core.policy` is kept as an alias.
- **`yoraito_core.period`**: period keys, fiscal years, working days, holidays and due dates.
- **`yoraito_core.redact`**: token, secret and PII redaction for logs, prompts and evidence.
- **`yoraito_core.trace`**: a trace id in a context variable, with outbound headers and ASGI middleware.
- **`yoraito_core.netguard`**: URL and address checks for connectors, webhooks and the local API.
- **`yoraito_core.skills`**: skill manifests, a loader and an explainable selector with input fit and
  a confusable-skill warning.
- **`yoraito_core.tools`**: a tool registry with JSON schemas, validation, side-effect gating and an
  audited invocation path.
- **`yoraito_core.llm`**: one client for OpenAI-compatible endpoints and Anthropic, with retries,
  a circuit breaker, tool calling, JSON mode, usage and cost. `llm_litellm` is an optional adapter.
- **`yoraito_core.aiboundary`**: provider and model allowlists, token and spend ceilings, redaction.
- **`yoraito_core.prompts`**: versioned templates, a strict renderer and a redacted prompt log.
- **`yoraito_core.agent`**: a tool-calling loop with events, a skill step, budgets and a stop condition.
- **`yoraito_core.runlog`**: a redacted JSONL run log with rotation and a digest.
- **`yoraito_core.eval`**: record, replay and grade model and tool calls.
- **`yoraito_core.currency`**: ISO codes, scaled integers, balance aggregation.
- **`yoraito_core.fx`**: dated rates, direct and inverse, translation, and a provider interface.
- **`yoraito_core.mapping`**: layered account mapping with deterministic suggestions.
- **`yoraito_core.sqlguard`**: one statement, SELECT or WITH, period-bound checks.
- **`yoraito_core.files`** (extra): CSV, XLSX and PDF reading, CSV writing.
- **`yoraito_core.excel`** (extra): workbook building with a frozen header and autofilter.

The migration plan for the tools is in [docs/ADOPTION.md](docs/ADOPTION.md).
The full roadmap, including open-source components and the separate UI package, is in
[docs/ROADMAP.md](docs/ROADMAP.md). The genericity contract for every module is in
[docs/GENERICITY.md](docs/GENERICITY.md). Configuration is in
[docs/CONFIGURATION.md](docs/CONFIGURATION.md); copy `.env.example` to start. Connector read and write
coverage is in [docs/CONNECTORS.md](docs/CONNECTORS.md).

## A reference close

`examples/reference_close.py` runs one close end to end with the library: match two sources,
analyse the result, age an exception, sign off and produce a validated package. It is the shortest
way to see the intended composition.
