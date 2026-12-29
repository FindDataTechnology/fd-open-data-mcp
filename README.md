# fd-open-data-mcp · Wire (柏讯) Open-Data Ontology MCP

> **Wire (柏讯) product line** · the open-data supply line of [FindData Technology (寻数科技)](https://www.finddatatech.cloud) — open-source core for open-data ontology and semantic supply.

**English** | [简体中文](README.zh-CN.md)

An **open-data ontology MCP**: a semantic concept layer over multi-datasource
financial and economic data. You ask for data by **concept + entity** (for
example "price.close of a stock", "GDP of a country"); the server resolves the
concept to physical columns in each source, ranks candidate sources by quality
and reachability, fetches from the best one (with failover), caches per
concept, and refreshes on a per-concept schedule.

It consumes finddata's `fd-*` datasource registries and `fd-entities-indicators`
**read-only**, and adds the unified semantic layer on top.

## Why fd-open-data-mcp

- **Ask by concept + entity, not by source column.** A concept (GDP, price.close,
  …) is bound to physical columns across sources in `concept_bindings`, so
  callers do not need each provider's table, column, or native indicator code.
- **Ranked source selection with failover.** `source_rankings` scores each
  source × concept pair on quality, accessibility, and freshness fit; `read()`
  dispatches to ranked candidates and fails over to the next candidate on
  upstream failure — including per real-source failover inside a library (e.g.
  Eastmoney → Tencent → Sina behind akshare).
- **Read-through cache + scheduled refresh.** Observations are stored in
  `semantic_observations` keyed by (concept, entity, date) with their
  `source_used`; `schedules` / `executions` plus the crawl reconciler keep
  series fresh on per-concept frequency.
- **Cross-source entity identity.** `entity_source_identifiers` maps one entity
  (stock, country, …) to each source's native identifier, so the same entity
  resolves correctly per provider.
- **Small, honest MCP surface for agents.** The default `consumer` face exposes
  8 tools: six unified read tools (`capabilities` / `discover` / `list` / `get`
  / `read` / `coverage`) plus built-in cloud crawl requests (`crawl_request` /
  `crawl_request_status`). Management and control-plane handlers are internal
  Python APIs, not MCP tools.
- **Pluggable datasources.** Providers register through `fd-*` packages,
  setuptools entry points (`register-discovered`), or in-code seeds.
  `fd-open-data-mcp list-sources` derives each source's status from actual
  integration points (runner / direct / adapter / provider).

## Architecture & how it works

```
Consumed (read-only)                      Added by fd-open-data-mcp
 fd-* datasource registries               concept_bindings           (column -> concept)
 (akshare / yfinance / world /            entity_source_identifiers  (per-source entity ids)
  cn-report / cn-gov / edgar / wbgapi     source_rankings            (quality x reach x freshness)
  + entry-point packages)                  semantic_observations      (read-through cache)
 fd-entities-indicators                    fetch_log / schedules / executions / crawl_policies
   indicator_defs (concept vocabulary)      entities / entity_relationships (graph)
        │
   Wiring CLI: import-catalog, consume-concepts, propose-bindings,
               seed-entities, generate-schedules, register-discovered
        │
   Runtime: read() -> cache hit? : dispatch (ranked + failover) -> cache -> fetch_log
   Consumer MCP: unified six read tools (capabilities/discover/list/get/read/coverage)
                 + built-in cloud crawl request (crawl_request/crawl_request_status)
```

**Wiring pipeline** (CLI, idempotent — re-running is safe):

- `migrate` creates the ontology tables.
- `import-catalog` scans provider registries into `sources` / `functions` /
  `columns`; pass one provider name (`import-catalog akshare`) to import a
  single source.
- `consume-concepts` loads concept families and concepts from the
  `indicator_defs` vocabulary.
- `propose-bindings` proposes `column → concept` bindings with `confidence` +
  `provenance`; below-threshold bindings stay out of dispatch.
- `seed-entities` seeds per-source entity identifiers (stock codes for
  akshare/yfinance, ISO codes for World Bank, …).
- `generate-schedules` creates refresh schedules from concept frequency.
- `register-discovered` scans entry points and registers installed datasource
  packages (e.g. `fd-cn-report`, `fd-polygon`).

**Read path:** `read()` checks the read-through cache first; on a miss or stale
range it dispatches across ranked sources with failover, writes observations to
`semantic_observations`, and records the outcome in `fetch_log`.

### MCP tool surface (default face: `consumer`, 8 tools)

**Consumer `tools/list` = 8 tools.** Registration is face-scoped:
`FaceScopedFastMCP` forwards only the active face's declared tools to FastMCP at
decoration time — consumer declares 8, public 6, local 1 (union 9 = live
manifest in `tool-surface.json`). Unset `FD_OPEN_DATA_FACE` means `consumer`.

| Tool | Scope | What it does |
|------|-------|--------------|
| `capabilities` | `data:read` | Supported kinds, filters, identity keys, tool list (call first) |
| `discover` | `data:read` | Fuzzy natural-language search over concepts / entities (call once) |
| `list` | `data:read` | Browse concepts, entities, vertical records (hotel/restaurant/flower) and control-plane read models |
| `get` | `data:read` | Fetch one item by identity (concept id/code, entity type+code, …) |
| `read` | `data:read` | Read observation series and vertical KPI/time-series via `kind` |
| `coverage` | `data:read` | Coverage and gaps for any kind/identity/filter |
| `crawl_request` | `data:crawl:request` | Built-in cloud crawl request: give `target_url` (or `source` + fields), optional `cadence`; probes and creates the request for the signed-in caller; `dry_run=True` only probes |
| `crawl_request_status` | `data:crawl:request` | List the caller's requests or inspect one (`task_id`) and fetch delivered rows (`include_result`) |

Faces (`FD_OPEN_DATA_FACE`):

- `consumer` (default) — the 8 tools above; login grants make `grant.sub` the
  request owner automatically.
- `public` — only the six read tools, with the data-range guard (verified,
  non-deprecated concepts only). No crawl request, no management tools.
- `local` — only the local-node execution hook `crawl_run_task` used by
  `POST /local/rpc` (requires `FD_OPEN_DATA_FACE=local` on that server); not
  exposed through the consumer MCP.

Legacy tool names (`ai_search`, `semantic_search*`, `list_concepts`,
`read_series`, `hotel_*`, `restaurant_*`, `flower_*`, `source_probe`,
`source_request`, `crawl_tasks`, `data_flow_*`, …) are retired from every MCP
face and never registered at startup; `tool_migrations.py` keeps the old →
unified name map for documentation. Their Python readers remain internal
helpers where unified surfaces reuse them.

### Registry expansion and the read boundary

The unified `list` surface also returns entries from the **unified indicator
registry** (`registry_entries` table) that passed the naming-quality gate
(verified), covering world_bank / gta_panel / china_city_panel / the
fd_open_data mirror.

- **Merge semantics**: local concepts (`concepts` table) first, registry entries
  after (ordered by domain, semantic_code); entries whose semantic_code
  duplicates a local concept code are deduped (the local row wins). Registry
  rows carry `native_code` and `source_db` identity fields, so retrieval works
  with either the native or the semantic code. Without that table in the local
  DB, the surface falls back to the pure local catalog.
- **Read boundary (important)**: this server does **not** read observation data
  for external-registry indicators — `read` on registry indicators does not
  return external-source data in this version. The expansion affects the
  indicator dictionary only, not any data-reading capability.

### Design notes / v1 limitations

- **Propose-confirm flow**: column→concept bindings carry `confidence` +
  `provenance`; below-threshold bindings stay out of dispatch (into the review
  queue). One real fetch promotes a binding to `sample-confirmed`.
- **Ranking** is per `(source × concept)`, self-tuning from `fetch_log`
  (bounded — one failure never removes a source).
- **Conflict policy**: one cached value per `(concept, entity, date)` with its
  `source_used`; cross-source values are never merged.
- **LLM providers** power semantic enrichment / cross-language concept
  mapping. v1 uses rule tables + `semantic_type` hints.

## Data sources

The dispatcher `run_upstream()` routes by source name to runners and adapters;
direct sources (`cn-report`, `polygon`, `datacommons`) bypass the proxy pool.
Run `fd-open-data-mcp list-sources` for the authoritative list in your
installation — status is derived from the integration points themselves
(runner, direct fetch path, adapter, provider catalog), with the legend:

- ✅ `registered` — a runner / direct fetch path / adapter can serve it
- ⚠️ `catalog only` — registered in the provider catalog, no fetch path
- ❌ `not wired` — only a curated description exists

Integration points in this repository:

- **Runners** (`fd_open_data_mcp/fetch/runner.py`): `akshare`, `yfinance`,
  `edgar`, `wbgapi`, `nbs-gdp` (+ `nbs` alias), `polygon`, `datacommons`.
- **Adapters** (`fd_open_data_mcp/adapters/`, a per-`(source, command)` adapter
  registry): `akshare`, `yfinance`, `wbgapi`, `datacommons`.
- **Direct sources** (`fd_open_data_mcp/fetch/instrumentation.py`):
  `cn-report`, `polygon`, `datacommons`.
- **Provider catalog** (`fd_open_data_mcp/catalog/providers.py`): `akshare`,
  `yfinance`, `world` (CKAN + Chinese NBS statistics), `cn-report`, `cn-gov`,
  `edgar`, `wbgapi`. Path-based providers only load when the finddata workspace
  is present; in-code seeds work standalone.
- **Entry-point packages** register through `register-discovered` (e.g.
  `fd-polygon`, `fd-cn-report` installed alongside this package).

Keyed sources need credentials in the environment (never commit them):
`EDGAR_IDENTITY` for SEC EDGAR, `DC_API_KEY` for Google Data Commons,
`POLYGON_API_KEY` for Polygon. Keyless sources (e.g. wbgapi, akshare) work
without keys.

## Quick start

### 1. One-command install (PyPI)

A single self-contained block that bootstraps the whole finddata open-data stack
(hub + datasource packages + the ontology database). Re-runnable; stops at the
first error.

```bash
# 1) Install the full stack from PyPI.
#    fd-open-data-protocol comes in transitively; fd-polygon and fd-cn-report
#    self-register via entry points. Drop "[data]" for a light install (MCP
#    server + CLI only, no akshare/yfinance SDKs). "[data]" excludes the
#    browser-rendering stack; add it via "[data,browser]" when
#    scrapling/playwright is needed.
pip install "fd-open-data-mcp[data]" fd-polygon fd-cn-report

# 2) Initialize the ontology DB and wire every layer: catalog -> concepts
#    -> column bindings -> per-source entity ids -> refresh schedules
#    -> manifest.
fd-open-data-mcp migrate \
  && fd-open-data-mcp import-catalog \
  && fd-open-data-mcp consume-concepts \
  && fd-open-data-mcp propose-bindings \
  && fd-open-data-mcp seed-entities \
  && fd-open-data-mcp generate-schedules \
  && fd-open-data-mcp register-discovered

# 3) Start the MCP server (stdio transport, for any MCP client).
fd-open-data-mcp serve
```

Real-data fetching needs datasource keys in the environment (never commit
them): `POLYGON_API_KEY`, `EDGAR_IDENTITY`, plus the `LLM_*` / `ES_*` vars
required by `fd-cn-report`. See each package's configuration section.

### 2. Zero-setup dev stack (Docker Compose)

Bring up PostgreSQL + Redis + the engine (MCP server and the `/panel` console on
`http://localhost:8300/panel`) with one command. The `init` service runs
`migrate` + `import-catalog` automatically, loading the in-code example catalog
(World Bank `wbgapi` is key-free, so a fetch works out of the box; providers
that need a local workspace or API keys are skipped with a reason, never a
crash):

```bash
docker compose -f docker-compose.dev.yaml up --build
# MCP endpoint:  http://localhost:8300/mcp
# panel:         http://localhost:8300/panel
# teardown + reset data:  docker compose -f docker-compose.dev.yaml down -v
```

Note: the panel ships **dark** (no auth) in this dev stack — never expose it
publicly without setting `PANEL_TOKEN` or `LOGTO_*` (see [SECURITY.md](SECURITY.md)).

### 3. Run the CLI against your own database

```bash
# 0. Optional: point at PostgreSQL. Default is SQLite at
#    fd_open_data_mcp/metadata/daas.db.
export FD_OPEN_DATA_MCP_DATABASE_URL=<db url>

# 1. Create the ontology tables
fd-open-data-mcp migrate

# 2. Import catalogs from installed providers
#    or a single provider: fd-open-data-mcp import-catalog akshare
fd-open-data-mcp import-catalog

# 3. Consume indicator_defs as concepts and propose column->concept bindings
fd-open-data-mcp consume-concepts
fd-open-data-mcp propose-bindings

# 4. Seed per-source entity identifiers (stocks for akshare/yfinance, countries for worldbank)
fd-open-data-mcp seed-entities

# 5. Generate refresh schedules from concept frequency
fd-open-data-mcp generate-schedules

# 6. Register entry-point datasource packages
fd-open-data-mcp register-discovered

# 7. Smoke-check the wiring
fd-open-data-mcp list-sources
fd-open-data-mcp rank-sources --concept-id 234

# 8. Read by concept + entity (read-through cache + ranked dispatch + failover)
fd-open-data-mcp read --concept-id 234 --entity-type stock --entity-id 1 --date 2024-07-26
```

### 4. Start the MCP server

```bash
fd-open-data-mcp serve                                # FastMCP, stdio transport (default)
fd-open-data-mcp serve --transport http --port 8300   # Streamable HTTP, MCP endpoint at /mcp
```

When the HTTP transport is exposed beyond localhost, set `MCP_BEARER_TOKEN` at
deploy time — requests must then carry the matching bearer token (see
`fd_open_data_mcp/server.py` and `Dockerfile`). The panel is served alongside at
`/panel` unless `SERVE_PANEL=0`.

### 5. Development install

```bash
uv sync                  # base install
uv sync --extra data     # full datasource support (akshare, yfinance, edgar, world bank, ...)
uv sync --extra dev      # + pytest
```

The database path defaults to `fd_open_data_mcp/metadata/daas.db`, overridable
via `FD_OPEN_DATA_MCP_DATABASE_URL`. `FINDDATA_ROOT` locates a `finddata/`
workspace with `fd-*` providers when one is present.

**Note**: before using SEC EDGAR data, set
`EDGAR_IDENTITY="your_email@example.com"` in the environment.

### Environment keys

| Variable | Needed by | Required for |
|----------|-----------|--------------|
| `POLYGON_API_KEY` | `fd-polygon` | US equity fetches |
| `EDGAR_IDENTITY` | edgar adapter | SEC EDGAR fetches |
| `DC_API_KEY` | datacommons | Google Data Commons |
| `LLM_API_KEY`, `LLM_BASE_URL`, `LLM_MODEL` | `fd-cn-report` | AI extraction from report PDFs |
| `ES_URL` (+ `ES_API_KEY` or `ES_USERNAME`/`ES_PASSWORD`) | `fd-cn-report` | ES index/search |

These keys are **not** required to install or start the server — only for live
fetches against keyed sources. Write them to `.env` (gitignored), never to
source or a commit.

## Control plane & operations

### Crawl control center (panel + reconciler)

A policy describes **what to crawl**: concept × entity scope × date range ×
frequency × mode. `CrawlPolicy` objects are created on the panel, compiled into
`CrawlPlan`s by the reconciler, and executed by `scraw-fd-open-data-mcp` writing
into `semantic_observations`.

```bash
# Start the control panel (default http://0.0.0.0:8000)
FD_OPEN_DATA_MCP_DATABASE_URL=<db url> fd-open-data-mcp panel

# Run the reconciler once (due policies -> launch; close stale runs)
python -m fd_open_data_mcp.refresh.reconciler
```

Environment variables:

- `PANEL_TOKEN` — when set, `/panel/*` requires it (header `X-Panel-Token`,
  `?token=`, or cookie).
- `POLICY_MAX_FETCHES` (default `50000`) — plan-size guardrail; a due policy
  whose fetch estimate exceeds it is rejected (recorded as a failed run) unless
  the policy sets `force`.
- `RECONCILER_LAUNCHER` — `scrapyd` (default) or `k8s` (`K8sJobLauncher`).
- `SCRAPYD_URL` / `SCRAW_PLAN_DIR` (scrapyd launcher); `SCRAW_K8S_NAMESPACE` /
  `SCRAW_K8S_IMAGE` / `SCRAW_K8S_DATABASE_URL` / `SCRAW_K8S_REDIS_URL` (k8s
  launcher).
- `FD_PROXY_FORWARDER` — empty for local dev (the injection layer returns a
  direct sentinel → direct egress); cluster crawling uses a standalone
  `fd-proxy-service` forwarder for proxy selection.
- `FD_PROVIDER_CREDENTIAL_KEY` — root key for caller-bound provider keys (BYOK,
  AES-256-GCM at rest). Unset ⇒ the BYOK store fails closed (bind/read raise);
  it never falls back to plaintext or a shared key.
- `EDGE_API_TOKEN` — bearer for `POST /edge/revoke`; unset ⇒ the admin surface
  is disabled (503). Edge runners use their own `fwk_` key (`X-FD-Edge-Key`).

### Source discovery

The former `fd-scraw-harness` domain converged into the engine: the discovery
pipeline turns a website / industry lead into an approvable datasource
registration —

```
discovery -> candidates -> analyses -> manifests (draft -> approved | rejected) -> registration
```

State lives in the `discoveries` / `candidates` / `analyses` / `manifests`
tables. Eight internal admin functions (scope `data:admin`) handle persistence,
protocol validation, coverage checks, and draft decisions; they are **not MCP
tools** and are invoked via panel / CLI / control API. The module is
deterministic — no LLM, no browser: discovery and manifest drafting belong to
FACET work agents. `/panel/funnel` is the read-only funnel view. See
[docs/source-discovery.md](docs/source-discovery.md) and
[skills/fd-source-discovery/SKILL.md](skills/fd-source-discovery/SKILL.md).

### Provider plane (placement / BYOK / edge)

`placement=cloud` providers run in this process; `placement=edge` providers are
run by a customer-side runner and only deliver observations to
`POST /edge/observations` over the same `write_cache` path (the hub never calls
them upstream and holds no source credential). Pairing: `POST /edge/pair` with
a one-time token; the returned long key is shown once. A token (and the key it
mints) is bound to exactly one provider: delivering for any other provider is
rejected with 403. `credential=user` providers resolve the caller's key at
`run_upstream` and return `needs_key_binding` when unbound — never a shared
fallback.

Re-pair an edge key (legacy unbound or provider change) — a key minted before
provider binding has `provider_name = NULL` and every delivery fails closed with
`403 key_not_bound`; issue a new one-time token for the provider and pair
again:

```bash
# On the hub host (operator):
FD_OPEN_DATA_MCP_DATABASE_URL=<db url> \
  fd-open-data-mcp re-pair-key --provider edge-api --email ops@example.com
# -> {"token": "fwp_...", "expires_in_hours": 24, "provider": "edge-api", ...}

# On the edge host (customer), redeeming the token stores the new key 0600:
python -c 'from fd_open_data_mcp.edge.runner import pair; \
  print(pair("https://hub.example.com", "fwp_..."))'
```

Verify by posting one observation with the new key and confirming HTTP 200 /
`"accepted": true`, or run the edge chain probe
(`python -m fd_open_data_mcp.probe.edge_chain`).

### Proxy pool & circuit breaker

The fetch stack rotates IPs through a **proxy pool** to avoid source bans, with
per-(source, real_source × proxy_ip) circuit breakers. Key files:
`fd_open_data_mcp/proxy/` (selector, breaker, ban rules, injection);
real-source failover in `fd_open_data_mcp/fetch/dispatch.py`.

### Standard real-source names

Real sources declared by the protocol's `real_sources` priority list include:

- `eastmoney` — Eastmoney (A-share primary, via akshare)
- `tencent` — Tencent Finance (A-share failover)
- `sina` — Sina Finance (A-share alternative)
- `yahoo_finance` — Yahoo Finance (global markets, via yfinance)

Libraries (`akshare`, `yfinance`) call several real sources underneath; the
breaker tracks health per real source, not per library, enabling smart failover.

### LLM configuration (PDF report extraction)

`fd-cn-report` uses an LLM to extract financial indicators from annual-report
PDFs (see the [fd-cn-report](https://github.com/FindDataTechnology/fd-cn-report)
repository):

```bash
# fd-open-data-mcp/.env
LLM_BASE_URL=…/api/plan/v1     # Ark endpoint
LLM_API_KEY=…                  # Ark key
LLM_MODEL=deepseek-v4-flash
```

`LLM_API_KEY` and `OPENAI_API_KEY` (legacy) are both accepted; `LLM_API_KEY`
wins when both are set.

## Evidence & verification

- **Test suite** — `tests/` holds the pytest suite:

  ```bash
  uv run --with pytest pytest -q
  ```

  Tests marked `network` are skipped by default (`tests/conftest.py`); set
  `RUN_NETWORK_TESTS=1` to include them. CI runs the suite with a pgvector
  PostgreSQL service (`python -m pytest tests -q -m "not network"`).

- **CI gates** — [.github/workflows/build-check.yml](.github/workflows/build-check.yml)
  runs: OSS sanitization (`python scripts/oss_sanitize.py .`), package build +
  `twine check dist/*`, tool-surface conformance
  (`python scripts/selfcheck_surface.py`), schema drift check
  (`alembic upgrade head` + `alembic check`), vocabulary conformance
  (`python scripts/check_vocabulary_conformance.py`), price caliber gate
  self-check (`python scripts/price_caliber_gate.py --selfcheck`), knowledge
  surface integrity tests, and the unit test suite.

- **README gate** — both language files are checked by a deterministic verifier
  for required sections, banned legacy names / unfinished markers, relative
  links, and bilingual cross-links:

  ```bash
  node scripts/tide-readme-verify.mjs --files README.md,README.zh-CN.md --repo-name fd-open-data-mcp
  ```

- **Package status** — current version `0.5.65` (`fd_open_data_mcp/__init__.py`,
  also the latest release on PyPI). PyPI releases run from
  [.github/workflows/release.yml](.github/workflows/release.yml) on `v*` tags;
  container images are built by [.github/workflows/image.yml](.github/workflows/image.yml)
  through the shared `FindDataTechnology/fd-ci` workflow. The `Dockerfile`
  serves Streamable HTTP on `:8300`.

- **Specifications** — living specs live in [openspec/specs/](openspec/specs/)
  (28 capability specs), historical change proposals in
  [openspec/changes/archive/](openspec/changes/archive/), and architecture
  decisions in [docs/adr/](docs/adr/).

## Links

- **Website**: https://www.finddatatech.cloud
- **GitHub**: https://github.com/FindDataTechnology/fd-open-data-mcp
- **PyPI**: https://pypi.org/project/fd-open-data-mcp/
- **Related package**: [fd-cn-report](https://github.com/FindDataTechnology/fd-cn-report) — Chinese financial-report datasource
- **Repository guides**: [INSTALL.md](INSTALL.md) · [CONFIG.md](CONFIG.md) · [SECURITY.md](SECURITY.md) · [CONTRIBUTING.md](CONTRIBUTING.md) · [CHANGELOG.md](CHANGELOG.md)
- **Docs**: [DEPLOYMENT.md](docs/DEPLOYMENT.md) · [source-discovery.md](docs/source-discovery.md) · [price-sources.md](docs/price-sources.md) · [SEMANTIC_SEARCH_GUIDE.md](docs/SEMANTIC_SEARCH_GUIDE.md) · [GRAPH_SEARCH_GUIDE.md](docs/GRAPH_SEARCH_GUIDE.md) · [local-node.md](docs/local-node.md) · [self-serve-crawler.md](docs/self-serve-crawler.md)
- **Agent skills**: [skills/fd-open-data/SKILL.md](skills/fd-open-data/SKILL.md) · [skills/fd-source-discovery/SKILL.md](skills/fd-source-discovery/SKILL.md)
- **中文 README**: [README.zh-CN.md](README.zh-CN.md)

## License

MIT — see [LICENSE](LICENSE).