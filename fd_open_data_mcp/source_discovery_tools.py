"""Source-discovery pipeline internal handlers (scope ``data:admin``; not MCP tools).

Domain tools that replace fd-scraw-harness's standalone MCP server + CLI
approval state. They only do deterministic state / validation / coverage:

- ``source_discovery_record``   record a discovery run + its candidates
- ``source_discovery_list``     list discovery runs, or one run's candidates/manifests
- ``source_analysis_save``      store one page/source analysis snapshot
- ``source_manifest_validate``  dry-run DatasourceManifest YAML validation
- ``source_manifest_save``      validate + store a draft manifest
- ``source_manifests``          list the manifest queue / approved set
- ``source_manifest_decide``    approve / reject a draft manifest
- ``source_coverage_check``     coverage of a candidate URL/name vs registered sources

Discovery search, page analysis and manifest drafting are agent work owned by
Facet work (see ``skills/fd-source-discovery/SKILL.md``); these tools never call
an LLM and never fetch the open web. State lands in the central
``fd_open_data`` tables the panel funnel already reads.
"""
from __future__ import annotations

from fastmcp import FastMCP
from sqlalchemy.orm import Session

from fd_open_data_mcp.annotations import annotations_for
from fd_open_data_mcp.db import get_database
from fd_open_data_mcp import source_discovery as sd


def register_source_discovery_tools(mcp: FastMCP) -> None:
    """Attach the source-discovery domain tools to the given FastMCP instance."""

    def _session() -> Session:
        return get_database().get_session()

    @mcp.tool(annotations=annotations_for("source_discovery_record"))
    def source_discovery_record(
        query: str,
        query_type: str = "keyword",
        candidates: list[dict] | None = None,
        status: str = "discovered",
    ) -> dict:
        """Record one source-discovery run and its candidate data sources.

        The Facet agent runs the web search itself and passes the candidates
        in; this tool is the durable ledger (``discoveries`` + ``candidates``)
        the panel funnel reads. Each candidate is scored against already
        registered sources (``crawl_sources`` + non-rejected manifests) and
        gets ``coverage_status`` = covered | partial | new plus an
        ``adjusted_score`` (covered ×0.3, partial ×0.7).

        Args:
            query: The keyword or URL the run was about.
            query_type: ``keyword`` or ``url``.
            candidates: ``[{url, title?, description?, estimated_data_type?,
                score? (0-100)}]`` — duplicates by URL are dropped.
            status: Discovery row status (default ``discovered``).

        Returns:
            ``{discovery, candidates: [...]}`` or ``{error, detail}``.
        """
        s = _session()
        try:
            out = sd.record_discovery(s, query=query, query_type=query_type,
                                      candidates=candidates, status=status)
            if "error" not in out:
                s.commit()
            return out
        finally:
            s.close()

    @mcp.tool(annotations=annotations_for("source_discovery_list"))
    def source_discovery_list(discovery_id: int | None = None,
                              limit: int = 20) -> dict:
        """List discovery runs, or drill into one run's candidates and manifests.

        Args:
            discovery_id: When given, return that run + its candidates
                (sorted by score) + its manifests; otherwise recent runs.
            limit: Max runs to return when listing (1-100).

        Returns:
            ``{discoveries: [...]}`` or ``{discovery, candidates, manifests}``;
            ``{error: "not_found"}`` for an unknown discovery_id.
        """
        s = _session()
        try:
            if discovery_id is not None:
                return sd.discovery_detail(s, discovery_id)
            return sd.list_discoveries(s, limit=limit)
        finally:
            s.close()

    @mcp.tool(annotations=annotations_for("source_analysis_save"))
    def source_analysis_save(
        candidate_id: int,
        page_url: str | None = None,
        page_title: str | None = None,
        dom_snapshot: str | None = None,
        api_endpoints: str | None = None,
        data_tables: str | None = None,
        download_links: str | None = None,
        forms: str | None = None,
        raw_analysis: str | None = None,
    ) -> dict:
        """Store one page/source analysis snapshot for a candidate.

        The agent supplies the evidence (DOM structure, API endpoints, tables,
        download links, forms); structured values may be passed as JSON text.
        Large text is capped at 200k chars per field.

        Args:
            candidate_id: Candidate the analysis belongs to.
            page_url: Analyzed URL (defaults to the candidate's URL).
            page_title / dom_snapshot / api_endpoints / data_tables /
            download_links / forms / raw_analysis: Evidence fields.

        Returns:
            ``{analysis, candidate_id, discovery_id}`` or ``{error}``.
        """
        s = _session()
        try:
            out = sd.save_analysis(
                s, candidate_id=candidate_id, page_url=page_url,
                page_title=page_title, dom_snapshot=dom_snapshot,
                api_endpoints=api_endpoints, data_tables=data_tables,
                download_links=download_links, forms=forms,
                raw_analysis=raw_analysis)
            if "error" not in out:
                s.commit()
            return out
        finally:
            s.close()

    @mcp.tool(annotations=annotations_for("source_manifest_validate"))
    def source_manifest_validate(manifest_yaml: str) -> dict:
        """Dry-run validation of a DatasourceManifest YAML (fd-open-data-protocol).

        Pydantic schema check plus the harness structural gates: at least one
        function, non-empty command, fetch.module must look like ``pkg.mod:func``,
        concept columns must exist (warnings for quality issues).

        Returns:
            ``{valid, name, label, source_url, functions, failures, warnings}``.
        """
        return sd.validate_manifest_yaml(manifest_yaml)

    @mcp.tool(annotations=annotations_for("source_manifest_save"))
    def source_manifest_save(
        discovery_id: int,
        manifest_yaml: str,
        analysis_id: int | None = None,
        model_used: str | None = None,
    ) -> dict:
        """Validate and store a draft DatasourceManifest under a discovery run.

        Invalid YAML is refused (``saved: false`` with failures) and nothing is
        stored; a valid manifest lands as ``status='draft'`` with its coverage
        against registered sources computed for the approver.

        Args:
            discovery_id: Discovery run the manifest derives from.
            manifest_yaml: Full DatasourceManifest YAML.
            analysis_id: Optional analysis row that informed the manifest
                (must belong to the same discovery).
            model_used: Optional model/agent identifier for provenance.

        Returns:
            ``{saved, valid, manifest, warnings, coverage}`` or failures/error.
        """
        s = _session()
        try:
            out = sd.save_manifest(
                s, discovery_id=discovery_id, manifest_yaml=manifest_yaml,
                analysis_id=analysis_id, model_used=model_used)
            if out.get("saved"):
                s.commit()
            return out
        finally:
            s.close()

    @mcp.tool(annotations=annotations_for("source_manifests"))
    def source_manifests(status: str | None = None, limit: int = 20) -> dict:
        """List DatasourceManifest rows (draft queue / approved / rejected).

        Args:
            status: Optional filter ``draft`` | ``approved`` | ``rejected``.
            limit: Max rows (1-100).

        Returns:
            ``{manifests: [{id, discovery_id, source_name, model_used, status,
            validation_error, landed, ...}], total}`` — YAML omitted; use the
            funnel panel for full history.
        """
        s = _session()
        try:
            return sd.list_manifests(s, status=status, limit=limit)
        finally:
            s.close()

    @mcp.tool(annotations=annotations_for("source_manifest_decide"))
    def source_manifest_decide(manifest_id: int, decision: str,
                               reason: str | None = None) -> dict:
        """Approve or reject a draft manifest (operator gate).

        ``approve`` re-validates the stored YAML — an invalid manifest can
        never become approved. Only ``draft`` rows can be decided; replays on
        an already-decided row return ``invalid_state`` (no silent flip).
        The result includes ``landed``: whether a ``crawl_sources`` row with
        the same name already exists in the platform inventory.

        Args:
            manifest_id: Manifest row id.
            decision: ``approve`` or ``reject``.
            reason: Optional rejection reason (recorded on the row).

        Returns:
            ``{ok, manifest: {..., landed}}`` or ``{ok: false, error, ...}``.
        """
        s = _session()
        try:
            out = sd.decide_manifest(s, manifest_id=manifest_id,
                                     decision=decision, reason=reason)
            if out.get("ok"):
                s.commit()
            else:
                s.rollback()
            return out
        finally:
            s.close()

    @mcp.tool(annotations=annotations_for("source_coverage_check"))
    def source_coverage_check(url: str | None = None,
                              name: str | None = None) -> dict:
        """Check whether a candidate source is already covered (read-only).

        Compares against landed ``crawl_sources`` and non-rejected manifests:
        same name or same-host equal/nested URL → ``covered``; draft-only match
        or same host different path → ``partial``; otherwise ``new``.

        Args:
            url: Candidate URL.
            name: Candidate source name.

        Returns:
            ``{status, matches, checked}`` or ``{error: "need_url_or_name"}``.
        """
        s = _session()
        try:
            return sd.coverage_check(s, url=url, name=name)
        finally:
            s.close()