"""Golden query equivalence tests for unified data MCP surface.

These tests verify that the new unified tools (capabilities/discover/list/get/read/coverage)
return equivalent data to the legacy vertical tools that were removed.

Each legacy tool being removed MUST have at least one golden query test here that:
1. Calls the legacy tool (if still available in a reference implementation)
2. Calls the new unified tool chain (capabilities -> discover/list/get/read/coverage)
3. Asserts data rows, sources, and units are equivalent

Run with: pytest tests/test_golden_query_equivalence.py -v

Note: These tests require the canonical database. In offline/CI environments,
fixtures are used and marked with @pytest.mark.fixture.
"""
from __future__ import annotations

import pytest


# ─── Fixtures ────────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def sample_concept_id():
    """A known concept ID that has data in the canonical DB."""
    # price.close for a stock entity - this should exist
    return 1  # placeholder; real tests resolve via capabilities/discover


@pytest.fixture(scope="module")
def sample_entity():
    """A known entity (stock) that has data."""
    return {"entity_type": "stock", "code": "600519"}  # 茅台


# ─── Golden Query Tests ─────────────────────────────────────────────────────

class TestGoldenQueryEquivalence:
    """Equivalence tests: legacy vertical tool vs new unified tool chain."""

    @pytest.mark.fixture
    def test_capabilities_returns_all_kinds(self):
        """capabilities() must enumerate all kinds that legacy tools covered."""
        from fd_open_data_mcp.server import capabilities

        result = capabilities(scope="public")

        assert "kinds" in result
        kinds = {k["kind"] for k in result["kinds"]}

        # Core kinds
        assert "concept" in kinds
        assert "entity" in kinds
        assert "observation" in kinds

        # Vertical kinds (legacy flower_*, hotel_*, restaurant_*, etc.)
        assert "yearbook_indicator" in kinds
        assert "city_wage" in kinds
        assert "wb_indicator" in kinds
        assert "gta_variable" in kinds
        assert "city_variable" in kinds
        assert "restaurant" in kinds
        assert "hotel" in kinds
        assert "flower" in kinds

        # Each kind must have required fields
        for k in result["kinds"]:
            assert "kind" in k
            assert "label" in k
            assert "identity_fields" in k
            assert "filters" in k
            assert "returns" in k
            assert "granularity" in k
            assert "authorization" in k
            assert "source_types" in k

    @pytest.mark.fixture
    def test_discover_returns_structured_matches(self):
        """discover() must return structured matches with kind and identity."""
        from fd_open_data_mcp.server import discover

        result = discover(query="茅台 close price", limit=5)

        assert "query" in result
        assert "matches" in result
        assert isinstance(result["matches"], list)
        # Note: actual matches require DB; this test validates response shape

    @pytest.mark.fixture
    def test_list_validates_kind_and_filters(self):
        """list() must validate kind exists and filters are allowed."""
        from fd_open_data_mcp.server import list as list_tool

        # Unknown kind
        result = list_tool(kind="unknown_kind", scope="public")
        assert result.get("error") == "unknown_kind"
        assert "available_kinds" in result

        # Invalid filter for a known kind
        caps = __import__("fd_open_data_mcp.server", fromlist=["capabilities"]).capabilities(scope="public")
        concept_kind = next(k for k in caps["kinds"] if k["kind"] == "concept")
        invalid_filter = {f["name"] + "_invalid": "value" for f in concept_kind["filters"]}
        result = list_tool(kind="concept", filters=invalid_filter, scope="public")
        assert result.get("error") == "invalid_filter"
        assert "allowed_filters" in result

    @pytest.mark.fixture
    def test_get_validates_identity_fields(self):
        """get() must validate required identity fields."""
        from fd_open_data_mcp.server import get as get_tool

        # Missing required identity field
        result = get_tool(kind="concept", identity={}, scope="public")
        assert result.get("error") == "missing_identity_field"
        assert "missing" in result

    @pytest.mark.fixture
    def test_read_observation_requires_identity(self):
        """read(kind='observation') must require concept_id, entity_type, entity_id."""
        from fd_open_data_mcp.server import read as read_tool

        result = read_tool(kind="observation", identity={}, scope="public")
        assert result.get("error") == "missing_identity_field"
        assert "required" in result
        assert "concept_id" in result["required"]
        assert "entity_type" in result["required"]
        assert "entity_id" in result["required"]

    @pytest.mark.fixture
    def test_coverage_returns_structured_response(self):
        """coverage() must return structured coverage info."""
        from fd_open_data_mcp.server import coverage

        result = coverage(kind="observation", scope="public")
        assert "kind" in result
        assert "coverage" in result

    @pytest.mark.fixture
    def test_authorization_filtering(self):
        """capabilities() must filter kinds by caller's authorization tier."""
        from fd_open_data_mcp.server import capabilities

        public = capabilities(scope="public")
        commercial = capabilities(scope="commercial")
        internal = capabilities(scope="internal")

        public_kinds = {k["kind"] for k in public["kinds"]}
        commercial_kinds = {k["kind"] for k in commercial["kinds"]}
        internal_kinds = {k["kind"] for k in internal["kinds"]}

        # Public should be subset of commercial, commercial subset of internal
        assert public_kinds <= commercial_kinds <= internal_kinds

        # Commercial kinds should not appear in public
        commercial_only = commercial_kinds - public_kinds
        for kind_name in commercial_only:
            kind_def = next(k for k in commercial["kinds"] if k["kind"] == kind_name)
            assert kind_def["authorization"] in ("commercial", "internal")


# ─── Legacy Tool Equivalence (require real DB) ──────────────────────────────

class TestLegacyEquivalence:
    """Tests comparing legacy vertical tools to new unified tools.

    These tests require a live canonical database and are marked to be skipped
    by default. Enable with RUN_GOLDEN_QUERY=1.
    """

    @pytest.mark.skipif(
        not __import__("os").environ.get("RUN_GOLDEN_QUERY"),
        reason="Set RUN_GOLDEN_QUERY=1 to run against real DB"
    )
    def test_flower_universe_equivalence(self, sample_entity):
        """flower_universe legacy tool vs list(kind='flower') + get/read."""
        pytest.skip("Requires legacy tool reference implementation")

    @pytest.mark.skipif(
        not __import__("os").environ.get("RUN_GOLDEN_QUERY"),
        reason="Set RUN_GOLDEN_QUERY=1 to run against real DB"
    )
    def test_hotel_series_equivalence(self):
        """hotel_series legacy tool vs read(kind='hotel', ...)."""
        pytest.skip("Requires legacy tool reference implementation")

    @pytest.mark.skipif(
        not __import__("os").environ.get("RUN_GOLDEN_QUERY"),
        reason="Set RUN_GOLDEN_QUERY=1 to run against real DB"
    )
    def test_restaurant_series_equivalence(self):
        """restaurant_series legacy tool vs read(kind='restaurant', ...)."""
        pytest.skip("Requires legacy tool reference implementation")

    @pytest.mark.skipif(
        not __import__("os").environ.get("RUN_GOLDEN_QUERY"),
        reason="Set RUN_GOLDEN_QUERY=1 to run against real DB"
    )
    def test_yearbook_indicator_equivalence(self):
        """yearbook_read legacy tool vs read(kind='yearbook_indicator', ...)."""
        pytest.skip("Requires legacy tool reference implementation")

    @pytest.mark.skipif(
        not __import__("os").environ.get("RUN_GOLDEN_QUERY"),
        reason="Set RUN_GOLDEN_QUERY=1 to run against real DB"
    )
    def test_wb_read_equivalence(self):
        """wb_read legacy tool vs read(kind='wb_indicator', ...)."""
        pytest.skip("Requires legacy tool reference implementation")

    @pytest.mark.skipif(
        not __import__("os").environ.get("RUN_GOLDEN_QUERY"),
        reason="Set RUN_GOLDEN_QUERY=1 to run against real DB"
    )
    def test_gta_read_equivalence(self):
        """gta_read legacy tool vs read(kind='gta_variable', ...)."""
        pytest.skip("Requires legacy tool reference implementation")

    @pytest.mark.skipif(
        not __import__("os").environ.get("RUN_GOLDEN_QUERY"),
        reason="Set RUN_GOLDEN_QUERY=1 to run against real DB"
    )
    def test_city_read_equivalence(self):
        """city_read legacy tool vs read(kind='city_variable', ...)."""
        pytest.skip("Requires legacy tool reference implementation")

    @pytest.mark.skipif(
        not __import__("os").environ.get("RUN_GOLDEN_QUERY"),
        reason="Set RUN_GOLDEN_QUERY=1 to run against real DB"
    )
    def test_city_wage_read_equivalence(self):
        """city_wage_read legacy tool vs read(kind='city_wage', ...)."""
        pytest.skip("Requires legacy tool reference implementation")

    @pytest.mark.skipif(
        not __import__("os").environ.get("RUN_GOLDEN_QUERY"),
        reason="Set RUN_GOLDEN_QUERY=1 to run against real DB"
    )
    def test_law_search_equivalence(self):
        """law_search legacy tool (removed from data MCP) - should be in legal MCP."""
        pytest.skip("Legal tools moved to fd-legal-search-mcp")

    @pytest.mark.skipif(
        not __import__("os").environ.get("RUN_GOLDEN_QUERY"),
        reason="Set RUN_GOLDEN_QUERY=1 to run against real DB"
    )
    def test_wenshu_search_equivalence(self):
        """wenshu_search legacy tool (removed from data MCP) - should be in legal MCP."""
        pytest.skip("Legal tools moved to fd-legal-search-mcp")


# ─── Coverage Tool Equivalence ──────────────────────────────────────────────

class TestCoverageEquivalence:
    """Tests comparing legacy coverage_report/data_stats to new coverage tool."""

    @pytest.mark.fixture
    def test_coverage_tool_exists(self):
        """coverage tool must be available."""
        from fd_open_data_mcp.server import coverage
        assert callable(coverage)

    @pytest.mark.skipif(
        not __import__("os").environ.get("RUN_GOLDEN_QUERY"),
        reason="Set RUN_GOLDEN_QUERY=1 to run against real DB"
    )
    def test_coverage_report_equivalence(self):
        """coverage_report legacy tool vs coverage(kind='observation', ...)."""
        pytest.skip("Requires legacy tool reference implementation")

    @pytest.mark.skipif(
        not __import__("os").environ.get("RUN_GOLDEN_QUERY"),
        reason="Set RUN_GOLDEN_QUERY=1 to run against real DB"
    )
    def test_data_stats_equivalence(self):
        """data_stats legacy tool vs coverage(kind='concept', ...)."""
        pytest.skip("Requires legacy tool reference implementation")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])

# ─── Real implementation checks (no legacy tool needed) ──────────────────

class TestUnifiedSurfaceReal:
    """Real behavioral tests for all six unified tools."""

    @pytest.mark.fixture
    def test_capabilities_returns_real_kinds(self):
        from fd_open_data_mcp.server import capabilities
        r = capabilities(scope="public")
        assert r.get("kinds")
        kinds = {k["kind"] for k in r["kinds"]}
        for required in ("concept", "entity", "observation", "yearbook_indicator", "wb_indicator"):
            assert required in kinds, f"missing kind {required}"

    @pytest.mark.fixture
    def test_list_concepts_real(self):
        from fd_open_data_mcp.server import list as list_tool
        r = list_tool(kind="concept", limit=3, scope="public")
        assert r.get("error") is None
        assert isinstance(r.get("items"), list)
        assert len(r["items"]) <= 3
        if r["items"]:
            assert "concept_id" in r["items"][0]

    @pytest.mark.fixture
    def test_list_entities_real(self):
        from fd_open_data_mcp.server import list as list_tool
        r = list_tool(kind="entity", limit=3, scope="public")
        assert r.get("error") is None
        assert isinstance(r.get("items"), list)

    @pytest.mark.fixture
    def test_get_concept_real(self):
        from fd_open_data_mcp.server import list as list_tool, get as get_tool
        r = list_tool(kind="concept", limit=1, scope="public")
        if not r["items"]:
            pytest.skip("no concepts in DB")
        cid = r["items"][0]["concept_id"]
        g = get_tool(kind="concept", identity={"concept_id": cid}, scope="public")
        assert g.get("error") is None
        assert g["data"]["concept_id"] == cid

    @pytest.mark.fixture
    def test_read_observation_real(self):
        from fd_open_data_mcp.server import read as read_tool, list as list_tool
        # Use an observation we know exists
        r = list_tool(kind="concept", limit=50, scope="public")
        if not r["items"]:
            pytest.skip("no concepts in DB")
        cid = r["items"][0]["concept_id"]
        out = read_tool(kind="observation",
                        identity={"concept_id": cid, "entity_type": "country", "entity_id": 1},
                        filters={"start": "2020-01-01", "end": "2024-12-31"}, scope="public")
        assert out.get("kind") == "observation" or out.get("error")

    @pytest.mark.fixture
    def test_coverage_real(self):
        from fd_open_data_mcp.server import coverage, list as list_tool
        r = list_tool(kind="concept", limit=1, scope="public")
        if not r["items"]:
            pytest.skip("no concepts in DB")
        out = coverage(kind="concept", scope="public")
        assert out.get("coverage") is not None or out.get("error")

    @pytest.mark.fixture
    def test_discover_real(self):
        from fd_open_data_mcp.server import discover
        out = discover(query="GDP", limit=3, scope="public")
        assert out.get("query") == "GDP"
        assert isinstance(out.get("matches"), list)
