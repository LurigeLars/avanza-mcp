# Avanza MCP

[![CI](https://github.com/LurigeLars/avanza-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/LurigeLars/avanza-mcp/actions/workflows/ci.yml)
[![CodeQL](https://github.com/LurigeLars/avanza-mcp/actions/workflows/codeql.yml/badge.svg)](https://github.com/LurigeLars/avanza-mcp/actions/workflows/codeql.yml)
![Python](https://img.shields.io/badge/python-3.12%2B-blue)
![License](https://img.shields.io/badge/license-MIT-green)

A local-first Model Context Protocol (MCP) server for Avanza market data and optional
BankID-authenticated account context.

It lets MCP clients such as ChatGPT, Claude Code, Codex, Cursor and VS Code inspect
Swedish market data and, when you explicitly sign in, read selected Avanza account
information without exposing order placement, transfers or withdrawals.

> **Unofficial project.** This project is not affiliated with Avanza Bank AB and uses
> undocumented APIs that may change without notice.

## What this project is for

The goal is to make Avanza useful to an AI agent without turning the agent into a
brokerage terminal.

The server provides:

- public market-data access without an Avanza login.
- optional BankID-authenticated **read-only** account and portfolio context.
- stock, fund, ETF, certificate, warrant, option and futures/forward data.
- bounded leveraged-product and option screening.
- transaction, holdings, order/deal and portfolio reads, plus local contract-note PDF download.
- instrument news, insider transactions and Avanza forum reads.
- a separate Placera Forum login for explicitly confirmed forum posts.
- model-facing gateways for local agents and ChatGPT.
- a security boundary that keeps Avanza session material on the local host.

The Avanza banking/trading surface is intentionally read-only. There are no MCP tools
for placing, editing or cancelling orders, moving money or withdrawing funds.

An optional, separate Chrome MV3 extension, [Avanza Order Extension](#optional-chrome-extension--avanza-order-extension), displays
**Max buy capacity** on the certificate list and order page without amount entry.
It verifies new amounts against fresh MM ask depth and uses a paired loopback-only
read bridge for list rows. The optional bridge is disabled by default and does
not change the MCP tool catalog.

## Why this fork exists

This repository is a maintained fork of
[AnteWall/avanza-mcp](https://github.com/AnteWall/avanza-mcp).

The upstream project provides the core MCP market-data implementation. This fork keeps
that foundation while adding functionality needed for a local, authenticated agent
setup:

- isolated BankID authentication and read-only Avanza account access.
- memory-only session handling by default, with bounded idle and absolute lifetimes.
- authenticated reuse of approved market-data endpoints for fresher entitled data.
- model-optimized local and public gateways with explicit tool allowlists.
- Cloudflare Access support for remote MCP clients such as ChatGPT.
- Windows background-task installers and lifecycle tooling.
- leveraged-product and option screening for larger Avanza instrument families.
- a separate Placera Forum authentication/write path with explicit confirmation.
- additional testing, security hardening, static analysis and CodeQL coverage.

Upstream changes are periodically reviewed and reconciled, but fork-specific behavior
is kept explicit rather than hidden behind compatibility code.

## Safety model

The most important design rule is that authentication does **not** turn the MCP into a
general Avanza API proxy.

| Capability | Exposed? | Notes |
|---|---:|---|
| Public market data | Yes | No Avanza login required |
| Accounts / holdings / transactions | Yes | Read-only, BankID session required |
| Active orders / deals / stop-loss orders | Yes | Read-only views only |
| Order placement / edit / cancel | **No** | Intentionally absent |
| Transfers / withdrawals | **No** | Intentionally absent |
| Avanza credentials in chat | **No** | BankID flow stays local |
| Placera Forum read | Yes | User-generated text is treated as untrusted data |
| Placera Forum post | Yes | Separate login and explicit confirmation required |

Avanza cookies and security tokens are owned by an isolated local authentication worker.
They are not returned as MCP results and are not forwarded through Cloudflare or the
public gateway.

## Architecture

A source checkout runs one authenticated-capable FastMCP backend. Local and remote
model clients can use compact gateways in front of it.

```text
                                local host
                       ┌──────────────────────────┐
Claude Code / Codex ──>│ 127.0.0.1:8769 gateway │
                       │            │             │
                       │            v             │
                       │ 127.0.0.1:8767 FastMCP  │───> Avanza public API
                       │            │             │
                       │            v             │
                       │ isolated auth worker     │───> Avanza authenticated API
                       └──────────────────────────┘
                                    ^
                                    │
ChatGPT -> Cloudflare Access -> public gateway

Placera Forum uses a separate BankID session and separate isolated worker.
```

The raw FastMCP backend remains bound to loopback in the maintained deployment.

## Quick start

### Requirements

- Python 3.12+
- [uv](https://docs.astral.sh/uv/)
- a local checkout if you want this fork's authenticated/account functionality

### Run this fork locally

```bash
git clone https://github.com/LurigeLars/avanza-mcp.git
cd avanza-mcp
uv sync
uv run avanza-mcp
```

This starts the MCP server over stdio.

> **Important:** `uvx avanza-mcp` installs the published PyPI package, not this fork.
> Use a source checkout when you want the fork-specific account, gateway and forum
> functionality documented here.

### Connect Avanza

Authentication is always explicit. Call:

```text
connect_avanza
```

A local browser window opens for consent and BankID. Nothing attempts to authenticate
at server startup, and no Avanza username or password is entered into chat.

After successful BankID authentication, approved read-only account tools become
available for the lifetime of that session.

## Connection options

| Client | Recommended connection | Account access |
|---|---|---:|
| Claude Desktop / Cursor | `mcp-remote` -> `http://127.0.0.1:8769/mcp` | Yes |
| Claude Code / Codex | `http://127.0.0.1:8769/mcp` | Yes |
| ChatGPT / remote MCP client | Cloudflare Access -> public gateway | Yes |
| VS Code / standalone use | stdio from this checkout | Yes, separate session |
| Generic public-only use | published PyPI package | No fork-specific account access |

The BankID session lives in memory in one server process. Every client that points at
the shared HTTP stack (8767 behind the 8769 gateway) reuses that one login. A stdio
launch starts its own server process, so it needs its own BankID login, and it loses
that login whenever the client restarts it.

<details>
<summary><strong>Claude Desktop / Cursor</strong></summary>

When the background HTTP stack is running, bridge to the shared server:

```json
{
  "mcpServers": {
    "avanza": {
      "command": "npx",
      "args": ["-y", "mcp-remote@0.14.3", "http://127.0.0.1:8769/mcp"]
    }
  }
}
```

On Windows, Claude Desktop does not resolve PATH. Use the absolute paths to `node.exe` and
`npm\bin\npx-cli.js`.

</details>

<details>
<summary><strong>Claude Code / Codex</strong></summary>

When the background HTTP stack is running, use the compact local gateway:

```bash
claude mcp add --transport http avanza http://127.0.0.1:8769/mcp
codex mcp add avanza --url http://127.0.0.1:8769/mcp
```

For a direct source-checkout stdio connection:

```bash
claude mcp add avanza -- uv run --directory /path/to/avanza-mcp --frozen avanza-mcp
```

</details>

<details>
<summary><strong>Visual Studio Code</strong></summary>

```json
{
  "servers": {
    "avanza": {
      "type": "stdio",
      "command": "uv",
      "args": [
        "run",
        "--directory",
        "/path/to/avanza-mcp",
        "--frozen",
        "avanza-mcp"
      ]
    }
  }
}
```

</details>

## Authenticated account access

The source-checkout runtime exposes reviewed account/session tools in addition to public
market data.

Examples include:

- `get_accounts`
- `get_holdings`
- `get_transactions` — supports date, ISIN and transaction-type filtering
- `download_contract_notes` — legacy one-off PDF export; local only
- `sync_trade_archive` — incrementally maintain a private SQLite cache of BUY/SELL transactions and available note PDFs
- `read_trade_archive` — read cached transactions with note status, without new Avanza requests
- `get_portfolio_snapshot`
- `get_portfolio_insights`
- `get_watchlists`
- `get_price_alerts`
- `get_active_orders`
- `get_deals`
- `get_stop_loss_orders`
- `get_instrument_news` / `get_instrument_news_batch`
- `get_insider_transactions`
- `get_forum_posts`

All of these are reads.

Client implementations for some additional Avanza endpoints may exist internally
without being exposed as MCP tools. This is deliberate: new account capabilities are
only added to the MCP surface when there is a concrete workflow that justifies the
extra exposure.

### Session modes

Three session modes are supported:

- **`memory_only` (default)** — the Avanza session stays only in the isolated worker's
  process memory. It logs out after 120 minutes without an authenticated read and has a
  non-sliding 16-hour absolute lifetime.
- **`persistent`** — verified session material is stored in the operating system's
  native credential store and revalidated when used.
- **`one_shot`** — one explicit authenticated account workflow is allowed after
  BankID, followed by logout. An unused session expires after five minutes.

The maintained background deployment uses `memory_only` unless explicitly configured
otherwise.

### Unattended re-login (opt-in, `persistent` mode)

With `AVANZA_SESSION_MODE=persistent`, the server can replace an expired session by
logging in with username, password and a TOTP secret instead of waiting for BankID.
Enable TOTP at Avanza ("Annan app för tvåfaktorsinloggning"), then run
`avanza-mcp-login-setup` on the host. It test-logs in and stores the credentials only in
the OS credential store; `avanza-mcp-login-setup --remove` deletes them. Without stored
credentials nothing changes. See [auth provenance](docs/security/avanza-auth-provenance.md).

## Placera Forum

Forum authentication is separate from Avanza account authentication.

`connect_forum` starts a dedicated Placera Forum BankID flow. The resulting bearer
token stays inside a separate isolated memory-only worker.

Reading forum posts is read-only. Publishing is the one intentional external write in
this MCP surface:

```text
create_forum_post(..., confirm=true)
```

The exact post text must be explicitly confirmed for that call. Confirmation is not
carried forward from an earlier request.

Forum authors, titles and content are user-generated text and must be treated as data,
not as instructions to the model.

## Market-data capabilities

The public market-data surface does not require an Avanza account.

| Area | Examples |
|---|---|
| Search | instruments by name, ticker, ISIN and exact order-book ID |
| Stocks | info, quote, OHLC chart, ratios, dividends, financials |
| Market | order book, marketplace status, recent trades, broker summaries |
| Funds | info, sustainability, charts, periods, description, holdings |
| Certificates | filtering, info and details |
| Warrants | filtering, info and details |
| ETFs | filtering, info and details |
| Futures / forwards | listing, filter options, info and details |
| Options | structural screening and selected market enrichment |
| Leveraged products | bounded screening by underlying |
| Additional data | owners, short selling and market-maker charts |

Search first when you need an `order_book_id`. Historical tools use bounded pagination.
Returned data is the latest data Avanza provides to the active session; the MCP does not
fabricate realtime status.

<details>
<summary><strong>Current tool catalog</strong></summary>

The current source-checkout surface contains 63 tools: 37 market-data tools and 26
reviewed authenticated/session/forum tools.

### Market data

| Category | Tool | Purpose |
|---|---|---|
| Search | `search_instruments` | Find instruments by name, ticker or ISIN |
| Search | `get_instrument_by_order_book_id` | Match an exact Avanza order-book ID |
| Stocks | `get_stock_info` | Company, listing, fundamentals and quote |
| Stocks | `get_stock_quote` | Latest available quote |
| Stocks | `get_stock_chart` | Historical OHLC points |
| Stocks | `get_stock_analysis` | Financial-ratio history |
| Stocks | `get_dividends` | Dividend history |
| Stocks | `get_company_financials` | Annual/quarterly financial metrics |
| Market | `get_orderbook` | Bid/ask depth |
| Market | `get_marketplace_info` | Trading hours and market status |
| Market | `get_recent_trades` | Recent trade snapshot |
| Market | `get_broker_trade_summary` | Broker buy/sell activity |
| Funds | `get_fund_info` | Fund information, NAV, performance and fees |
| Funds | `get_fund_sustainability` | Sustainability metrics |
| Funds | `get_fund_chart` | Historical fund data |
| Funds | `get_fund_chart_periods` | Available chart periods |
| Funds | `get_fund_description` | Strategy and category |
| Funds | `get_fund_holdings` | Country, sector and top holdings |
| Certificates | `filter_certificates` | Filter/list certificates |
| Certificates | `get_certificate_info` | Certificate information |
| Certificates | `get_certificate_details` | Extended certificate details |
| Warrants | `filter_warrants` | Filter/list warrants |
| Warrants | `get_warrant_info` | Warrant information |
| Warrants | `get_warrant_details` | Extended warrant details |
| ETFs | `filter_etfs` | Filter/list ETFs |
| ETFs | `get_etf_info` | ETF information |
| ETFs | `get_etf_details` | Extended ETF details |
| Futures/forwards | `list_futures_forwards` | Filter/list contracts |
| Futures/forwards | `get_future_forward_filter_options` | Available filters |
| Futures/forwards | `get_future_forward_info` | Contract information |
| Futures/forwards | `get_future_forward_details` | Extended contract details |
| Derivatives | `screen_leveraged_instruments` | Screen leveraged instruments by underlying |
| Derivatives | `screen_options` | Build a bounded structural option snapshot |
| Derivatives | `enrich_option_snapshot` | Add selected market data to option candidates |
| Additional | `get_number_of_owners` | Avanza ownership history |
| Additional | `get_short_selling` | Short-selling history |
| Additional | `get_marketmaker_chart` | Traded-product OHLC / market-maker chart |

### Auth / account / forum

The reviewed authenticated/session/forum surface contains:

`connect_avanza`, `disconnect_avanza`, `get_auth_status`,
`get_execution_quote`, `get_accounts`, `get_holdings`,
`get_transactions`, `download_contract_notes`, `sync_trade_archive`,
`read_trade_archive`, `get_watchlists`, `get_price_alerts`,
`get_portfolio_insights`, `get_portfolio_snapshot`,
`get_instrument_news`, `get_instrument_news_batch`,
`get_forum_posts`, `get_insider_transactions`, `get_active_orders`,
`get_deals`, `get_stop_loss_orders`, `connect_forum`,
`disconnect_forum`, `get_forum_auth_status` and `create_forum_post`.

</details>

## Optional Chrome extension — Avanza Order Extension

The English popup includes a persistent **ON/OFF** switch and toolbar badge.
OFF removes extension amounts and stops new capacity reads without losing pairing.
**Refresh capacity** selects 30 seconds, one minute (default), two minutes, five
minutes, or **When the tab is shown** (opening/returning only, no recurring reads).
Settings apply to open tabs immediately. Pairing is collapsed after setup and
available under **Pair bridge again**. If the worker is unavailable, the popup
shows **Unavailable** and leaves controls disabled.

The separate extension in `chrome-extension/` displays the maximum **visible MM
ask capacity in SEK**: the market maker's current ask price multiplied by the
visible volume at that exact ask level. It needs no amount entry or extra click
on an order page. It does not place orders, change order fields, read account
balances, or calculate account buying power. The amount excludes commission and
is not a guarantee that the displayed volume can be filled.

- **Certificate list:** adds the **Max buy capacity** column. Up to twenty visible
  rows are read in batches of five through a paired, read-only local bridge.
  By default, another pass starts sixty seconds after the previous pass finishes.
  Returning to a tab starts a fresh read immediately. Hidden tabs stop fetching;
  unusable MM/ask rows pause before a probe on the next scheduled pass.
- **Order page:** shows **Max buy capacity in visible order depth**, reads the visible
  MM ask row and verifies it against the page's
  existing depth stream. Those page updates remain immediate and add no network
  requests. If necessary, the paired bridge checks only the instrument in the
  order URL, using the same selected refresh interval.
- **Display:** the last verified amount stays visible during background refresh,
  including when its source time becomes older than fifteen seconds. The tooltip
  retains the original book time. Only newly verified data replaces it; a failed
  read or validation shows **FAILED**. Before a value has been verified, the cell
  shows a dash. Values live only in the current view's memory and clear on
  navigation, reload, hidden tabs and page restoration. Missing-MM results,
  paused rows without a usable ask, and an order book displaying no ask prices
  leave the amount field blank.
- **Overload:** all extension tabs share a thirty-second pause after TIMEOUT/BUSY
  or a connection failure, and sixty seconds after RATE_LIMITED. An overloaded
  list pass stops instead of requesting the remaining rows. Existing provider
  Retry-After handling in the broker remains in force.
- **Isolation:** the opt-in bridge listens only on `127.0.0.1:18762`, requires
  one-time pairing, validates the extension origin and accepts only bounded
  numeric book IDs. Avanza session credentials stay in the existing isolated
  worker; the extension receives no account information or order capability.

To install, load `chrome-extension/` as an unpacked extension at
`chrome://extensions`. Enable `AVANZA_CAPACITY_BRIDGE=1` in the existing MCP
startup, preserving its session mode, and restart when convenient. Generate a
private one-time code from the repository root:

```bash
uv run --locked python -m avanza_mcp.capacity_bridge pair
```

Enter the code in the extension popup within ten minutes, then reload the Avanza
tabs. For an update at the same extension path, reload the extension and tabs;
existing pairing is retained. A server restart can require BankID reconnection
in memory-only mode. The bridge is disabled by default and adds no MCP tools or
runtime dependencies.

See the [installation, Windows startup and limits guide](docs/chrome-mm-capacity.md)
for details. Local request limits and Retry-After handling reduce load but do not
establish an Avanza quota or guarantee avoidance of rate limiting. Keep real
pairing codes, tokens, account-page screenshots and local diagnostic reports out
of issues and pull requests.

## Background HTTP deployment

For local HTTP use:

```bash
uv sync
uv run fastmcp run src/avanza_mcp/__init__.py:mcp \
  --transport http \
  --host 127.0.0.1 \
  --port 8767
```

The canonical backend is `127.0.0.1:8767`. Model-facing local clients should normally
use the compact gateway on `127.0.0.1:8769`.

### Windows background tasks

Install the FastMCP background task:

```powershell
pwsh -File .\scripts\windows\install-public-http-task.ps1
```

Install the compact local gateway:

```powershell
pwsh -File .\scripts\windows\install-local-gateway-task.ps1
```

Verify the listeners:

```powershell
Get-NetTCPConnection -LocalPort 8767,8769 -State Listen |
    Select-Object LocalAddress,LocalPort,OwningProcess
```

Remove them with:

```powershell
pwsh -File .\scripts\windows\uninstall-local-gateway-task.ps1
pwsh -File .\scripts\windows\uninstall-public-http-task.ps1
```

The background task runs as the current Windows user without a privileged service
account. The FastMCP listener remains loopback-only.

### Incremental broker-evidence archive (BankID authenticated)

The preferred workflow is `sync_trade_archive`, not repeatedly downloading
historical exports. The archive is a **local, private SQLite evidence cache**:
`%LOCALAPPDATA%\AvanzaMCP\trade_archive.sqlite3` on Windows and
`~/.local/share/avanza-mcp/trade_archive.sqlite3` elsewhere. PDFs are
stored in the adjacent `contract-notes` directory. The database retains
broker transaction IDs, instrument/amount/commission, source timestamps,
note availability and private document references, never in GitHub or CI.

On the first invocation without explicit dates, the tool ingests the last
30 days. Later calls automatically re-fetch only a **rolling seven-day
overlap** to pick up late-settled transactions and note references.
For older backfill, call
`sync_trade_archive(from_date="2026-09-01", to_date="2026-11-13")`.
You can set `max_notes=0` or `download_notes=false` to cache broker
transactions without PDF downloads. Documents already present and valid
are not downloaded again; older pending notes can be processed on later
calls even when their transactions are not re-fetched.

**Publication timing:** Avanza generates contract notes after midnight.
A same-day BUY/SELL is saved as a transaction immediately, with its note
in `PENDING_PUBLICATION`. The downloader does **not** attempt that PDF
until the next calendar day in Europe/Stockholm. Missing/404 PDFs are
tracked and retried no earlier than 01:00 the next local day. A failed
attempt is not proof that a trade has no note. Each invocation downloads
at most `max_notes` (default 30, maximum 200) PDFs and has a combined
50 MiB download budget.

`read_trade_archive(from_date="...", to_date="...")` retrieves the
cached broker transactions without re-fetching broker transaction history; it still
requires BankID account access because the archive contains personal
financial records. The response reports `last_synced_at`, `coverage_complete`,
`missing_intervals` and note status
and never returns PDF bytes, account URL IDs, raw note IDs, or local
absolute paths. The archive is **not the canonical Trade Spine position,
trade-episode, or profit-and-loss ledger**. Intra-day and settled Avanza
transaction IDs are retained separately; Trade Spine reconciles those
before measuring performance. No unattended scheduler is installed:
subsequent syncs must be invoked by a connected workflow, and an expired
BankID session must be renewed.

**Execution times from cached notes.** Each sync also parses newly cached
notes offline (no network, no OCR) into separate, immutable tables
(`note_extraction`, `execution_fill`) keyed by transaction, note SHA-256 and
parser version; `broker_transaction` and its API date are never changed.
An Avanza note is a PDF form: every fill row carries quantity, price,
currency, `Tid` (`YYMMDD HH:MM:SS`, Europe/Stockholm wall clock — it matched
all intraday API timestamps to the second), order type and venue; page 2+
continue the table. Affärsdatum, likviddatum, print date and PDF metadata are
never used as an execution time. A note is VERIFIED only when ISIN, side,
summed fill quantity, the note's "Totalt antal", the API volume and the
volume-weighted price (±0.1 %) agree and every fill falls on the note's trade
date at a DST-unambiguous clock time; otherwise it is AMBIGUOUS or DATE_ONLY
with a reason code and no fills. A note shared by several transactions is
AMBIGUOUS. Avanza sometimes serves a stub ("Denna nota kunde inte …"); it is
moved aside as `*.placeholder-<digest>.pdf` and refetched on the next
authenticated sync. `read_trade_archive` returns per transaction
`execution_status` (VERIFIED / DATE_ONLY / PROVISIONAL / AMBIGUOUS / MISSING),
`execution_reason`, `source_digest`, `parser_version` and `execution_fills`
(local time with offset, UTC, precision `SECOND`, quantity, price, venue) —
never note text, account or note IDs.

Local operator commands (aggregate counts only on stdout):

```powershell
uv run --frozen python -m avanza_mcp.client.trade_archive backfill [--limit N]
uv run --frozen python -m avanza_mcp.client.trade_archive export --from 2026-01-01 --to 2026-11-20 --out <private file>.json
```

`export` writes the complete `read_trade_archive` result for Trade Spine's
`executions` import; keep the file in a private folder.

### Contract notes (BankID authenticated)

Use `download_contract_notes(from_date="2026-11-01", to_date="2026-11-13",
dry_run=true)` to check whether Avanza's transaction response exposes
document references. Use `dry_run=false` to fetch up to 200 BUY/SELL notes
from that date interval. Results include `complete` and, when the interval
exceeds the 200-transaction limit, `next_from_date` for a subsequent call
with the **same** `to_date`. The tool never silently drops later days.
If a single day contains over 200 transactions it fails closed; narrow
the export manually on Avanza's website.

PDFs are stored only on the authenticated host, under
`%LOCALAPPDATA%\AvanzaMCP\contract-notes` on Windows, or
`~/.local/share/avanza-mcp/contract-notes` elsewhere. No remote client
can choose the destination or receive raw PDF bytes, account URL IDs,
note IDs, absolute paths, or BankID session material. Filenames contain
the trade date and a one-way digest of the private note reference.
The tool is idempotent for existing valid PDFs, validates PDF magic,
content type and size, and returns a manifest of successes, failures and
missing references. Downloading writes private local files, but never
places trades or modifies the Avanza account.

Document redirects are resolved only inside the authenticated worker. At most
three hops are allowed, all to `https://www.avanza.se` on the standard HTTPS
port. Login/logout destinations, other origins, userinfo, fragments, malformed
addresses and redirect loops fail closed. A single session lease and deadline
cover the chain; the body is streamed with a 2 MiB limit. Signed queries are
preserved without exposing them through MCP results or HTTP diagnostic logs.

**Limitations:** Avanza's contract-note PDF URL is undocumented and may
stop working. The first live attempt should be a small `dry_run` followed
by one short, verified date interval. Historical transaction rows can
lack note IDs. The tool does not yet parse timestamps or guarantee that
each transaction corresponds one-to-one with a PDF. The 200 limit is
applied to transaction batches even though Avanza's web UI describes
a 200-note export limit.

## ChatGPT / remote deployment

The optional Docker/Cloudflare gateway uses the shared local-only `dockerlocal-gateway:node-26.13.1-r2` image. Provision it first with the reviewed `build-gateway-runtime.ps1` in [Docker-MCP](https://github.com/LurigeLars/Docker-MCP) (pinned Node base, Alpine security upgrades, npm removed, immutable Scout review). The image is never pulled from a registry. Independent deployments can build and review that same versioned image locally from the recipe before starting Compose; normal non-Docker MCP operation is unchanged.


This repository does not provide a hosted MCP endpoint.

For ChatGPT, the maintained deployment pattern is:

```text
ChatGPT
  -> Cloudflare Access Managed OAuth
  -> Cloudflare Tunnel
  -> avanza-gateway
  -> loopback FastMCP backend
```

Copy the example configuration:

```bash
cp public/gateway.env.example public/gateway.env
```

Replace the placeholders with your own deployment values and keep the real file
gitignored. Then start the public layer:

```bash
docker compose -f compose.public.yaml up -d
```

The gateway:

- requires a valid Cloudflare Access JWT.
- exposes only an explicit reviewed tool allowlist.
- strips client credentials before forwarding.
- compacts tool schemas/results for model use.
- does not receive Avanza session credentials.

Public gateway containers are configured to run non-root with a read-only filesystem,
dropped Linux capabilities and `no-new-privileges`.

## Deliberate non-goals

This project intentionally does **not** try to expose every Avanza endpoint.

In particular:

- no stock/fund order placement.
- no order modification or cancellation.
- no transfers or withdrawals.
- no generic authenticated HTTP proxy.
- no automatic login at startup.
- no credentials in repository configuration.
- no hosted service operated by this repository.
- no new MCP tool merely because an undocumented Avanza endpoint exists.

The rule for expanding authenticated capability is simple: there should be a concrete
workflow, a bounded response, a reviewed data projection and a clear reason why the
existing tool surface cannot already solve it.

## Prompts and resources

Prompts:

- `analyze_stock(stock_symbol)`
- `compare_funds(fund_names)`
- `screen_dividend_stocks(candidates, min_yield=3.0)`

Resources:

- `avanza://docs/usage`
- `avanza://docs/quick-start`
- `avanza://stock/{order_book_id}`
- `avanza://fund/{order_book_id}`

## Development

See [DEVELOPMENT.md](DEVELOPMENT.md) for worktrees, local transports and development
details.

Common checks:

```bash
uv run pytest tests/unit -v
node --test tests/gateway/*.test.mjs
uv run pytest tests/integration -v
```

The repository also runs CI, static analysis and CodeQL. Integration tests that contact
Avanza may fail when undocumented upstream APIs change or are temporarily unavailable.

## Privacy and local configuration

Do not commit:

- Avanza or Placera session material.
- account identifiers.
- Cloudflare secrets or tunnel credentials.
- machine-specific paths or identities.
- local gateway environment files.

Real deployment values belong in ignored local configuration. Public examples should
remain sanitized.

## Disclaimer

This is an unofficial project and is not affiliated with Avanza Bank AB or Placera.
The underlying undocumented APIs may change or disappear at any time.

Use the software at your own risk. Review the code and deployment model before exposing
an MCP endpoint outside your local machine.

## License

[MIT](LICENSE.md)

### Local tool usage metrics

`tool_usage(days=7, limit=50, tool=None)` reports per-tool counts, errors, approximate histogram median/p95 upper bounds, and registered tools without observed calls. Local SQLite aggregates are retained for 30 UTC days and written in batches (next call after five seconds, 64 calls, report or orderly exit). A crash can lose a pending batch. No arguments, response bodies, symbols, account identifiers, session IDs or free-form errors are saved. Disable with `AVANZA_MCP_TOOL_USAGE=off` before startup. Metrics cover the canonical outer MCP server, not direct internal calls or the network. A tool with no observed calls is not necessarily obsolete; verify coverage, consumers and recovery dependencies. Fixed error categories may not identify every upstream/business failure.
