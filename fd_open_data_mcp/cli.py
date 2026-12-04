"""fd-open-data-mcp CLI (Click).

Mirrors the MCP tools for shell use. Run ``fd-open-data-mcp --help``.
"""
from __future__ import annotations

import json
import os

import click

from fd_open_data_mcp import __version__
from fd_open_data_mcp.fetch.active_pool import (
    DEFAULT_POOL_TOP_N,
    DEFAULT_PREWARM_DAYS,
)


def _echo(obj) -> None:
    click.echo(json.dumps(obj, ensure_ascii=False, default=str, indent=2))


@click.group()
@click.version_option(__version__)
def cli():
    """fd-open-data-mcp: open-data ontology MCP."""


@cli.command("migrate")
def migrate_cmd():
    """Create all DB tables (idempotent)."""
    from fd_open_data_mcp.migrate import migrate

    r = migrate()
    click.echo(f"Initialized {r['table_count']} tables at {r['database_url']}")


@cli.group("cluster")
def cluster_grp():
    """Manage the multi-cluster worker fleet (add/list worker clusters)."""


@cluster_grp.command("add")
@click.option("--name", required=True, help="Unique cluster name, e.g. vultr-tokyo")
@click.option("--api-server", required=True, help="https://<host>:6443")
@click.option("--namespace", default="scraw", help="namespace crawl Jobs run in")
@click.option("--image", default=os.environ.get("SCRAW_K8S_IMAGE", "scraw-fd-open-data-mcp:latest"))
@click.option("--tag", "tags", multiple=True,
              help="real_source this cluster can fetch (e.g. eastmoney). Repeatable. Empty = wildcard.")
@click.option("--capacity", type=int, default=4, help="max concurrent open runs")
@click.option("--kubeconfig-secret", help="k8s Secret name holding this cluster's creds")
def cluster_add_cmd(name, api_server, namespace, image, tags, capacity, kubeconfig_secret):
    """Register (or update) a worker cluster. Onboarding step 3 of k8s/master/README.md."""
    from fd_open_data_mcp.db import get_database
    from fd_open_data_mcp.models import Cluster

    s = get_database().get_session()
    try:
        existing = s.query(Cluster).filter_by(name=name).first()
        if existing:
            existing.api_server = api_server
            existing.namespace = namespace
            existing.image = image
            existing.tags = list(tags) or None
            existing.capacity = capacity
            existing.kubeconfig_secret = kubeconfig_secret
            existing.enabled = True
        else:
            s.add(Cluster(name=name, api_server=api_server, namespace=namespace,
                          image=image, tags=list(tags) or None, capacity=capacity,
                          kubeconfig_secret=kubeconfig_secret))
        s.commit()
        row = s.query(Cluster).filter_by(name=name).first()
        _echo(row.toDict())
    finally:
        s.close()


@cluster_grp.command("list")
def cluster_list_cmd():
    """List registered worker clusters."""
    from fd_open_data_mcp.db import get_database
    from fd_open_data_mcp.models import Cluster

    s = get_database().get_session()
    try:
        rows = s.query(Cluster).order_by(Cluster.id).all()
        click.echo(f"{len(rows)} cluster(s):")
        for r in rows:
            click.echo(f"  [{r.id}] {r.name}  enabled={r.enabled}  tags={r.tags}  "
                       f"capacity={r.capacity}  api={r.api_server}")
    finally:
        s.close()


@cli.command("rebuild-rollups")
@click.option("--concept-id", type=int, default=None,
              help="rebuild one concept's rollups only (default: all concepts)")
def rebuild_rollups_cmd(concept_id):
    """Rebuild concept_source_stats + concept_coverage from row-level
    observations (add-data-stream-engine task 2.4). The ground-truth
    recompute the incremental write hook is verified against; also the
    backfill for observations written before the hook existed. Safe on a
    live system: plain SELECTs plus upserts of derived rows."""
    from fd_open_data_mcp.db import get_database
    from fd_open_data_mcp.visibility.coverage import rebuild_concept_rollups
    db = get_database()
    s = db.get_session()
    try:
        _echo(rebuild_concept_rollups(s, concept_id=concept_id))
    finally:
        s.close()


@cli.command("migrate-astock-daily")
@click.option("--symbol", "symbols", multiple=True,
              help="Restrict to one or more 6-digit symbols (default: all astock_daily).")
def migrate_astock_daily_cmd(symbols):
    """Bulk-migrate astock_daily OHLCV into semantic_observations.

    Idempotent (ON CONFLICT DO NOTHING). Backfills stocks missing from the
    semantic layer (e.g. 中国银行 601988, 平安银行 000001) from the legacy
    astock_daily table into System-B stock concepts (price.open/close/high/low,
    price.volume, price.amount).
    """
    from fd_open_data_mcp.db import get_database
    from fd_open_data_mcp.migrate import migrate_astock_daily

    s = get_database().get_session()
    try:
        _echo(migrate_astock_daily(s, symbols=list(symbols) or None))
    finally:
        s.close()


@cli.command("serve")
@click.option(
    "--transport",
    type=click.Choice(["stdio", "http"]),
    default="stdio",
    show_default=True,
    help="stdio = subprocess MCP client; http = long-running Streamable HTTP server.",
)
@click.option("--host", default="127.0.0.1", show_default=True, help="HTTP bind host.")
@click.option(
    "--port",
    default=8300,
    show_default=True,
    help="HTTP bind port (default matches the fd-daas-mcp gateway_upstreams row).",
)
def serve_cmd(transport, host, port):
    """Run the FastMCP server.

    Stdio by default (for local MCP clients). Use ``--transport http`` to run
    a long-running HTTP server; the MCP endpoint is then at
    ``http://<host>:<port>/mcp``.
    """
    from fd_open_data_mcp.server import main

    main(transport=transport, host=host, port=port)


@cli.command("panel")
@click.option("--host", default="0.0.0.0", show_default=True)
@click.option("--port", default=8000, show_default=True)
def panel_cmd(host, port):
    """Serve the crawl control-center panel (add-fund-crawl-control-center)."""
    import logging

    import uvicorn

    from fd_open_data_mcp.panel.app import app

    # The panel's background work (coverage refresh, pre-arm) reports at INFO;
    # without a root handler those lines were dropped and the loops ran dark
    # (2026-10-09: pre-arm evidence was unfindable in the pod logs). Same
    # convention as the package's other entry points.
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    uvicorn.run(app, host=host, port=port)


@cli.command("census")
def census_cmd():
    """Refresh the per-store data census (add-shard-aware-coverage).

    Local master: exact count + catalog size. Shards: catalog/stats probes
    over dblink (approximate rows, chunk count, time-range end) — never a
    fact-table scan. Requires the dblink extension on the master.
    """
    import json

    from fd_open_data_mcp.db import get_database
    from fd_open_data_mcp.visibility.census import refresh_census

    s = get_database().get_session()
    try:
        out = refresh_census(s)
    finally:
        s.close()
    click.echo(json.dumps(out, ensure_ascii=False, indent=1))


@cli.command("import-catalog")
@click.argument("provider", required=False)
def import_catalog_cmd(provider):
    """Import one (by name) or all fd-* provider registries."""
    from fd_open_data_mcp.catalog.importer import import_all, import_provider

    if provider:
        _echo(import_provider(provider))
    else:
        for r in import_all():
            _echo(r)


@cli.command("consume-concepts")
def consume_concepts_cmd():
    """Seed concept families + variables from the protocol vocabulary."""
    from fd_open_data_mcp.db import get_database
    from fd_open_data_mcp.semantic.concepts import consume_indicator_defs

    s = get_database().get_session()
    try:
        _echo(consume_indicator_defs(s))
    finally:
        s.close()


@cli.command("list-concepts")
@click.option("--entity-type", help="Restrict to one entity type (country, stock, ...)")
@click.option("--concept-family", help="Restrict to one concept family id (GDP, Population, ...)")
@click.option("--query", "query", default=None, help="Substring filter on code/name (or native_code for registry rows)")
def list_concepts_cmd(entity_type, concept_family, query):
    """List variables with their concept family (the two-level concept model)."""
    from fd_open_data_mcp.db import get_database
    from fd_open_data_mcp.semantic.concepts import list_concepts_with_family

    s = get_database().get_session()
    try:
        _echo(list_concepts_with_family(s, entity_type=entity_type, concept_family=concept_family, query=query))
    finally:
        s.close()


@cli.command("list-concept-families")
def list_concept_families_cmd():
    """List the concept families (the curated semantic vocabulary)."""
    from fd_open_data_mcp.db import get_database
    from fd_open_data_mcp.semantic.concepts import list_concept_families

    s = get_database().get_session()
    try:
        _echo(list_concept_families(s))
    finally:
        s.close()


@cli.command("import-crosswalks")
def import_crosswalks_cmd():
    """Ingest the shipped crosswalk registry (crosswalks/*.yaml) as mappings."""
    from fd_open_data_mcp.db import get_database
    from fd_open_data_mcp.semantic.crosswalk import import_crosswalks

    s = get_database().get_session()
    try:
        _echo(import_crosswalks(s))
    finally:
        s.close()


@cli.command("propose-bindings")
def propose_bindings_cmd():
    """Propose column->concept bindings."""
    from fd_open_data_mcp.db import get_database
    from fd_open_data_mcp.semantic.bindings import propose_bindings

    s = get_database().get_session()
    try:
        _echo(propose_bindings(s))
    finally:
        s.close()


@cli.command("seed-entities")
def seed_entities_cmd():
    """Seed akshare/yfinance/worldbank entity identifier mappings."""
    from fd_open_data_mcp.db import get_database
    from fd_open_data_mcp.entities.resolver import (
        seed_country_identifiers, seed_stock_identifiers,
    )

    s = get_database().get_session()
    try:
        _echo({"stocks": seed_stock_identifiers(s), "countries": seed_country_identifiers(s)})
    finally:
        s.close()


@cli.command("repair-stock-identifiers")
@click.option("--apply", is_flag=True, default=False,
              help="Write canonical identifiers (default: dry-run report only).")
def repair_stock_identifiers_cmd(apply):
    """Report/fix stock source-identifier drift.

    A stock's akshare identifier must equal its 6-digit code; yfinance must be
    the code with the .SS/.SZ/.HK suffix. Drift (e.g. 中国银行 -> akshare "02211"
    instead of "601988") breaks fetch() ranked dispatch. Dry-run lists drift;
    --apply re-seeds canonical akshare + yfinance for all stock entities
    (cn-report identifiers are never touched).
    """
    from fd_open_data_mcp.db import get_database
    from fd_open_data_mcp.entities.resolver import repair_stock_identifiers

    s = get_database().get_session()
    try:
        _echo(repair_stock_identifiers(s, apply=apply))
    finally:
        s.close()


@cli.command("re-pair-key")
@click.option("--provider", required=True,
              help="Edge provider the new key may deliver for (e.g. edge-api).")
@click.option("--email", default=None,
              help="Customer/operator email, recorded as the token label.")
def re_pair_key_cmd(provider, email):
    """Issue a one-time pairing token to replace a legacy (unbound) edge key.

    Pre-binding keys carry no provider and fail closed (403 key_not_bound).
    They cannot be retroactively bound: mint a new token for the provider, then
    on the edge host run the runner's ``pair`` with it (see README "Re-pair an
    edge key").
    """
    from fd_open_data_mcp.db import get_database
    from fd_open_data_mcp.edge import pairing

    s = get_database().get_session()
    try:
        out = pairing.issue_pairing_token(s, provider, label=email)
    finally:
        s.close()
    _echo({**out, "provider": provider,
           "next": "on the edge host: fd_open_data_mcp.edge.runner.pair(hub_url, token)"})


@cli.command("deprecation-map")
def deprecation_map_cmd():
    """Print the deprecated -> canonical concept alias record.

    Lists every deprecated concept (e.g. PRICE_CLOSE) and its canonical
    replacement (e.g. price.close) so callers can migrate off deprecated
    symbol stock-concept codes.
    """
    from fd_open_data_mcp.db import get_database
    from fd_open_data_mcp.entities.resolver import deprecation_map

    s = get_database().get_session()
    try:
        _echo(deprecation_map(s))
    finally:
        s.close()


@cli.command("rank-sources")
@click.option("--concept-id", type=int, required=True)
@click.option("--requested-date", default=None)
def rank_sources_cmd(concept_id, requested_date):
    from fd_open_data_mcp.db import get_database
    from fd_open_data_mcp.ranking.scorer import rank_sources_for_concept

    s = get_database().get_session()
    try:
        _echo(rank_sources_for_concept(s, concept_id, requested_date))
    finally:
        s.close()


@cli.command("read")
@click.option("--concept-id", type=int, required=True)
@click.option("--entity-type", required=True)
@click.option("--entity-id", type=int, required=True)
@click.option("--date", "dates", multiple=True, required=True)
@click.option("--source", default=None, help="Pin the read (and dispatch) to one source.")
@click.option("--all-sources", is_flag=True,
              help="Return every held row per date, best-ranked first; no dispatch.")
def read_cmd(concept_id, entity_type, entity_id, dates, source, all_sources):
    """Read a concept for an entity over one or more --date values."""
    from fd_open_data_mcp.db import get_database
    from fd_open_data_mcp.fetch.dispatch import read as _read

    s = get_database().get_session()
    try:
        _echo(_read(s, concept_id, entity_type, entity_id, list(dates),
                    source=source, all_sources=all_sources))
    finally:
        s.close()


@cli.command("generate-schedules")
def generate_schedules_cmd():
    from fd_open_data_mcp.db import get_database
    from fd_open_data_mcp.refresh.scheduler import generate_schedules

    s = get_database().get_session()
    try:
        _echo(generate_schedules(s))
    finally:
        s.close()


@cli.command("register-concept-sources")
@click.option("--site", default="tencent", show_default=True,
              help="Site tag for the registered rows (informational for federated members).")
def register_concept_sources_cmd(site):
    """Register every catalog source into platform crawl_sources (idempotent)."""
    from fd_open_data_mcp.db import get_database
    from fd_open_data_mcp.refresh.platform_mirror import register_concept_sources

    s = get_database().get_session()
    try:
        _echo(register_concept_sources(s, site=site))
    finally:
        s.close()


@cli.command("plan-crawl")
@click.option("--concept-id", "concept_ids", type=int, multiple=True, required=True,
              help="Wanted concept id (repeatable).")
@click.option("--entity-type", required=True, help="Entity type of the scope.")
@click.option("--entity-id", "entity_ids", type=int, multiple=True,
              help="Explicit entity id (repeatable). Omit for a filter/all scope.")
@click.option("--start", default=None, help="Date range start (e.g. 2024-01-01). Optional if --since-last.")
@click.option("--end", default=None, help="Date range end (e.g. 2024-12-31). Defaults to today.")
@click.option("--frequency", default=None, help="Cadence hint for the executor.")
@click.option("--since-last", is_flag=True, default=False,
              help="Derive start from max(date) already in semantic_observations (incremental).")
@click.option("--source", "sources", multiple=True,
              help="Restrict to specific source (repeatable). E.g., --source cn-report.")
@click.option("--out", "-o", default=None, help="Write the plan to this file (JSON).")
def plan_crawl_cmd(concept_ids, entity_type, entity_ids, start, end, frequency, since_last, sources, out):
    """Plan a concept crawl -> CrawlPlan (concepts in, methods out)."""
    import datetime as dt
    from fd_open_data_mcp.crawl.plan import DateRange, EntityScope
    from fd_open_data_mcp.crawl.planner import plan_crawl as _plan
    from fd_open_data_mcp.db import get_database

    # Validation: need --start or --since-last
    if not start and not since_last:
        raise click.UsageError("Either --start or --since-last is required")
    # Default end to today
    if not end:
        end = dt.date.today().isoformat()
    # If both --start and --since-last, --start wins (since_last ignored)
    if start and since_last:
        since_last = False

    s = get_database().get_session()
    try:
        plan = _plan(
            s, list(concept_ids),
            EntityScope(entity_type=entity_type, entity_ids=list(entity_ids) or None),
            DateRange(start=start, end=end, frequency=frequency),
            since_last=since_last,
            source_filter=list(sources) or None,
        )
    finally:
        s.close()
    data = plan.model_dump(mode="json")
    if out:
        with open(out, "w") as f:
            json.dump(data, f, ensure_ascii=False, indent=2, default=str)
        click.echo(
            f"CrawlPlan: {len(plan.wanted_concepts)} concept(s), "
            f"{len(plan.unroutable)} unroutable, {len(plan.unmapped)} unmapped -> {out}"
        )
    else:
        _echo(data)


@cli.command("migrate-data")
@click.argument("source", type=click.Choice([
    "astock", "astock-hk", "astock-us",
    "astock-balance", "astock-profit", "astock-cashflow",
]))
@click.option("--symbol", default=None, help="Scope to one symbol (sampling/verification).")
@click.option("--limit", type=int, default=None, help="Cap rows per column (sampling).")
def migrate_data_cmd(source, symbol, limit):
    """Migrate legacy crawled data into semantic_observations (reshape, not re-crawl)."""
    from fd_open_data_mcp.crawl.migrate import (
        migrate_astock_daily, migrate_stock_daily, migrate_financials,
    )
    from fd_open_data_mcp.db import get_database

    s = get_database().get_session()
    try:
        if source == "astock":
            _echo(migrate_astock_daily(s, symbol=symbol, limit=limit))
        elif source == "astock-hk":
            _echo(migrate_stock_daily(s, "astock_hk_daily", symbol=symbol, limit=limit))
        elif source == "astock-us":
            _echo(migrate_stock_daily(s, "astock_us_daily", symbol=symbol, limit=limit))
        elif source in ("astock-balance", "astock-profit", "astock-cashflow"):
            table = {"astock-balance": "astock_balance_sheet",
                     "astock-profit": "astock_profit_sheet",
                     "astock-cashflow": "astock_cash_flow"}[source]
            _echo(migrate_financials(s, table, symbol=symbol, limit=limit))
    finally:
        s.close()


@cli.command("list-cnreport-rules")
@click.option("--indicator", default=None)
@click.option("--document-type", default=None)
@click.option("--module", default=None)
@click.option("--kind", default=None)
@click.option("--limit", type=int, default=100)
def list_cnreport_rules_cmd(indicator, document_type, module, kind, limit):
    """Browse cn-report's extraction rules (llm_rules + script_rules)."""
    from fd_open_data_mcp.catalog.cnreport_rules import read_cnreport_rules

    rules, errors = read_cnreport_rules(None, indicator, document_type, module, kind, limit)
    _echo({"count": len(rules), "rules": rules, "errors": errors})


@cli.command("enumerate-wbgapi-indicators")
@click.option("--db", default=None)
def enumerate_wbgapi_indicators_cmd(db):
    """Enumerate all WDI indicators into columns + concepts + bindings."""
    from fd_open_data_mcp.catalog.wbgapi_enumerate import enumerate_wbgapi_indicators as _enum
    from fd_open_data_mcp.db import get_database

    s = get_database().get_session()
    try:
        _echo(_enum(s, db))
    finally:
        s.close()


@cli.command("register-datasource")
@click.argument("path")
def register_datasource_cmd(path):
    """Load a manifest (YAML/JSON/Python) and register it as a datasource."""
    from fd_open_data_protocol.loader import load_catalog

    from fd_open_data_mcp.catalog.register import register_datasource as _register
    from fd_open_data_mcp.db import get_database

    manifest = load_catalog(path)
    s = get_database().get_session()
    try:
        _echo(_register(manifest, s))
    finally:
        s.close()


@cli.command("register-discovered")
def register_discovered_cmd():
    """Auto-discover + register manifests from entry points + a datasources/ dir."""
    from fd_open_data_mcp.catalog.register import discover_datasources
    from fd_open_data_mcp.db import get_database

    s = get_database().get_session()
    try:
        _echo({"registered": discover_datasources(s)})
    finally:
        s.close()


@cli.command("seed-proxy-health")
def seed_proxy_health_cmd():
    """Seed proxy pool, ban-rules, and rate-limits with sensible defaults."""
    from fd_open_data_mcp.db import get_database
    from fd_open_data_mcp.proxy.seed import seed_all

    s = get_database().get_session()
    try:
        _echo(seed_all(s))
    finally:
        s.close()


@cli.command("probe-cycle")
def probe_cycle_cmd():
    """Run one proxy-health probe cycle (recover OPEN circuits, retire burned)."""
    from fd_open_data_mcp.probe.job import run_probe_cycle

    _echo(run_probe_cycle())


@cli.command("proxy-health")
@click.option("--outcomes", type=int, default=5, help="recent outcomes per source")
def proxy_health_cmd(outcomes):
    """Snapshot proxy-pool + circuit states + recent outcomes (operational view).

    Surfaces ``alert: sources_all_proxies_open`` when a source has no healthy
    proxy - ops should add/rotate proxy IPs for that source."""
    from fd_open_data_mcp.db import get_database
    from fd_open_data_mcp.models import Proxy
    from fd_open_data_mcp.proxy import circuit

    s = get_database().get_session()
    try:
        proxies = [
            {"id": p.id, "scheme": p.scheme, "ip": p.ip,
             "status": p.status, "label": p.label}
            for p in s.query(Proxy).all()
        ]
    finally:
        s.close()
    circuits = circuit.all_circuits()
    outcome_snap = {}
    for c in circuits:
        outcome_snap[c["source"]] = circuit.recent_outcomes(c["source"], outcomes)
    alert_sources = circuit.sources_all_proxies_open(None)
    _echo({
        "proxies": proxies,
        "circuits": circuits,
        "recent_outcomes": outcome_snap,
        "alert": {"sources_all_proxies_open": alert_sources},
    })


@cli.command("list-sources")
def list_sources_cmd():
    """List every known data source and whether anything can actually fetch it.

    Sources are enumerated from the integration points themselves — the runner
    table, the direct-fetch set, the adapter registry and the provider catalog —
    so this command cannot report a source as supported when nothing serves it,
    and it cannot omit a source that does have a dispatch path.

    Status legend:
      ✅ registered     a runner / direct fetch path / adapter can serve it
      ⚠️  catalog only   registered in the provider catalog, but no fetch path
      ❌ not wired       only a curated description exists; nothing can fetch it

    "via" names the integration point(s) backing each row (runner / direct /
    adapter / provider). Descriptions are curated and say what a source *is*,
    never whether it works.
    """
    from fd_open_data_mcp.adapters import registered as registered_adapters
    from fd_open_data_mcp.catalog.providers import PROVIDERS
    from fd_open_data_mcp.fetch.instrumentation import direct_sources
    from fd_open_data_mcp.fetch.runner import RUNNERS

    # Curated: what each source *is*. Never carries a status claim — status is
    # derived below from the integration points.
    DESCRIPTIONS = {
        "akshare": "A 股股票、基金等金融数据",
        "yfinance": "Yahoo Finance 全球股票数据",
        "cn-report": "中国财务报告提取（26 个工具，直连）",
        "nbs": "国家统计局直连 runner",
        "nbs-gdp": "国家统计局 GDP 数据",
        "cisa-industry": "工信部行业统计",
        "amac-fund": "基金业协会 AMAC 数据",
        "shfe-metal-futures": "上海期货交易所金属期货",
        "agriculture": "大连商品交易所农产品期货",
        "cme-agricultural-futures": "CME 农产品期货",
        "chemicals": "化工产品价格与 PMI",
        "electronics": "电子信息产业协会数据",
        "nonferrous": "有色金属产业数据",
        "flowers-kifc": "昆明国际花卉拍卖中心",
        "fin_platforms": "Wind 金融终端数据",
        "sac-securities": "证券业协会交易统计",
        "edgar": "SEC EDGAR - requires EDGAR_IDENTITY env var",
        "wbgapi": "World Bank data API",
        "datacommons": "Data Commons 统计库",
        "polygon": "Polygon.io 行情 API（直连，POLYGON_API_KEY）",
        "cn-gov": "China government open information",
        "world": "CKAN + Chinese NBS Statistics",
    }

    runners = set(RUNNERS)
    direct = set(direct_sources())
    adapters = {source for source, _command in registered_adapters()}
    providers = set(PROVIDERS)

    all_sources = sorted(
        set(DESCRIPTIONS) | runners | direct | adapters | providers
    )

    results = []
    for source in all_sources:
        via = []
        if source in runners:
            via.append("runner")
        if source in direct:
            via.append("direct")
        if source in adapters:
            via.append("adapter")
        if source in providers:
            via.append("provider")

        # A dispatch path is what makes a source fetchable; the provider catalog
        # alone only declares it.
        if source in runners or source in direct or source in adapters:
            status = "✅ registered"
        elif source in providers:
            status = "⚠️  catalog only"
        else:
            status = "❌ not wired"

        results.append({
            "source": source,
            "status": status,
            "via": via,
            "description": DESCRIPTIONS.get(source, ""),
        })

    summary = {
        "total": len(results),
        "registered": sum(1 for r in results if r["status"] == "✅ registered"),
        "catalog_only": sum(1 for r in results if r["status"].startswith("⚠️")),
        "not_wired": sum(1 for r in results if r["status"].startswith("❌")),
    }

    print("\n📊 Data Sources")
    print("=" * 96)
    print(f"{'Source':<25} {'Status':<18} {'Via':<24} {'Description'}")
    print("-" * 96)

    for r in results:
        print(
            f"{r['source']:<25} {r['status']:<18} "
            f"{','.join(r['via']) or '-':<24} {r['description']}"
        )

    print("-" * 96)
    print(
        f"\nTotal: {summary['total']} data sources"
        f" — registered: {summary['registered']}"
        f" / catalog only: {summary['catalog_only']}"
        f" / not wired: {summary['not_wired']}"
    )

    # Return JSON for programmatic use
    _echo({"sources": results, "summary": summary})


# ─── crawl visibility (add-crawl-visibility) ────────────────────────────────
@cli.command("scan")
def scan_cmd():
    """Run one crawl-watcher failure + stale-run scan tick.

    Reads ``policy_runs`` past the scan watermark, detects newly-failed /
    newly-refused / newly-stale runs, dedups via Redis, batches them into one
    notification (ServerChan → WeChat by default), and advances the watermark.
    Read-only: never mutates crawl state.
    """
    from fd_open_data_mcp.visibility.scan import scan_once
    from fd_open_data_mcp.db import get_database

    s = get_database().get_session()
    try:
        _echo(scan_once(s))
    finally:
        s.close()


@cli.command("digest")
def digest_cmd():
    """Emit the datasource-centric daily crawl digest (one WeChat message).

    WHAT HAPPENED (last 24h): per-``real_source`` ok/error + circuit state.
    WHAT WILL HAPPEN: today's scheduled policies projected to target
    datasources. Shares the snapshot with the ``crawl_status`` MCP tool.
    """
    from fd_open_data_mcp.visibility.digest import digest_once

    _echo(digest_once())


@cli.command("crawl-status")
def crawl_status_cmd():
    """Print the crawl status snapshot (the on-demand ``crawl_status`` payload).

    Structured datasource-centric view: recent runs, fleet health, stale runs,
    per-source fetch outcome, circuit state, and today's scheduled target
    datasources. Read-only.
    """
    from fd_open_data_mcp.visibility import snapshot
    from fd_open_data_mcp.db import get_database

    s = get_database().get_session()
    try:
        _echo(snapshot.build_snapshot(s))
    finally:
        s.close()


# ─── crawl coverage expansion (expand-crawl-coverage) ────────────────────────
@cli.command("coverage")
@click.option("--entity-type", default=None, help="Filter to one entity type.")
@click.option("--detail", is_flag=True, default=False,
              help="List per-concept rows (default: aggregated summary only).")
@click.option("--gap-only", is_flag=True, default=False,
              help="With --detail: list only never-crawled/stale concepts.")
@click.option("--by-provider", is_flag=True, default=False,
              help="Source-view mirror: per source, concepts served / covered / "
                   "stale / rank / sole_source (same caliber as the concept view).")
def coverage_cmd(entity_type, detail, gap_only, by_provider):
    """Coverage gap inventory: covered vs routable concepts (read-only).

    Same query as the ``coverage_report`` MCP tool and the digest's coverage
    section: per (concept x entity_type) routability, ever-crawled, watermark,
    and staleness vs the concept's frequency.

    ``--by-provider`` flips to the source view (``coverage_providers``): the
    same inventory aggregated per source, with the same watermark/stale caliber.
    """
    from fd_open_data_mcp.coverage.inventory import (
        CoverageNotMeasurable, coverage_inventory, coverage_summary,
        provider_coverage,
    )
    from fd_open_data_mcp.db import get_database

    s = get_database().get_session()
    try:
        if by_provider:
            try:
                _echo(provider_coverage(s, entity_type=entity_type, detail=detail))
            except CoverageNotMeasurable as exc:
                # 判不出 must exit non-zero, never print all-zero counts.
                raise click.ClickException(str(exc)) from exc
            return
        summary = coverage_summary(s)
        if not detail:
            _echo(summary)
            return
        rows = coverage_inventory(s, entity_type=entity_type)
        if gap_only:
            rows = [r for r in rows if not r["ever_crawled"] or r["stale"]]
        _echo({"summary": summary, "concepts": rows})
    finally:
        s.close()


@cli.command("coverage-expand")
@click.option("--resume", is_flag=True, default=False,
              help="Abort paused waves so the next tick plans a fresh wave "
                   "from the live gap set (operator resume).")
def coverage_expand_cmd(resume):
    """Run one coverage-expansion tick (the CronJob entrypoint).

    Drives the active wave (launch due policy chunks, advance the gate), or
    plans the next wave from the live gap inventory. Waves launch through
    launch_policy — the same single-flight/plan-size-guardrail path as
    policy_trigger_now.
    """
    from fd_open_data_mcp.coverage import expander
    from fd_open_data_mcp.db import get_database

    s = get_database().get_session()
    try:
        if resume:
            _echo(expander.resume(s))
        else:
            _echo(expander.expand_once(s))
    finally:
        s.close()


if __name__ == "__main__":
    cli()


@cli.command("price-pool")
@click.option("--add", "add_id", type=int, default=None,
              help="Add a configured member (needs --entity-type).")
@click.option("--remove", "remove_id", type=int, default=None,
              help="Remove a configured member (needs --entity-type).")
@click.option("--entity-type", default="stock")
@click.option("--recompute", is_flag=True,
              help="Recompute frequency membership from recorded requests.")
@click.option("--top-n", type=int, default=None)
def price_pool_cmd(add_id, remove_id, entity_type, recompute, top_n):
    """Inspect and maintain the price active pool.

    With no options it lists members and the reason each is there (config or
    frequency). --add/--remove maintain the configured side; --recompute
    re-derives the frequency side from request counts.
    """
    from fd_open_data_mcp.db import get_database
    from fd_open_data_mcp.fetch.active_pool import (
        add_config_member,
        pool_members,
        recompute_frequency_members,
        remove_config_member,
    )

    s = get_database().get_session()
    try:
        if add_id is not None:
            _echo({"added": add_config_member(s, entity_type, add_id)})
        if remove_id is not None:
            _echo({"removed": remove_config_member(s, entity_type, remove_id)})
        if recompute:
            _echo(recompute_frequency_members(
                s, top_n=top_n or DEFAULT_POOL_TOP_N))
        _echo({"members": pool_members(s), "count": len(pool_members(s))})
    finally:
        s.close()


@cli.command("prewarm-prices")
@click.option("--days", type=int, default=DEFAULT_PREWARM_DAYS, show_default=True,
              help="History depth to warm (default matches the backtest window cap).")
@click.option("--limit", type=int, default=None, help="Warm at most N members.")
@click.option("--concept", "concept_code", default="price.close", show_default=True)
def prewarm_prices_cmd(days, limit, concept_code):
    """Fill the recent window for every price-pool member (offline action).

    One unreachable symbol does not stop the others; the report names each
    result so a network blip is distinguishable from a broken pool.
    """
    from fd_open_data_mcp.db import get_database
    from fd_open_data_mcp.fetch.active_pool import prewarm

    s = get_database().get_session()
    try:
        _echo(prewarm(s, days=days, limit=limit, concept_code=concept_code))
    finally:
        s.close()
