"""Provider plane: BYOK, placement dispatch, edge pairing/delivery.

Covers tasks 2.1-2.4 (credential bridge), 3.1-3.3 (placement dispatch and
same-shape observations), and 4.1-4.3 (edge runner pairing/revocation).
"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from fd_open_data_mcp.fetch.cache import read_cache, write_cache
from fd_open_data_mcp.models import (
    Concept, EdgeConnectorKey, EdgeProviderState, Function, ProviderCredential,
    Source,
)
from fd_open_data_mcp.provider_credentials import (
    NeedsKeyBinding, bind_provider_key, get_provider_key, list_provider_keys,
    unbind_provider_key,
)
from fd_open_data_mcp.edge import pairing

ENCRYPTION_KEY = "test-root-key"
PLACEMENT = "cloud"


@pytest.fixture(autouse=True)
def _key_env(monkeypatch):
    monkeypatch.setenv("FD_PROVIDER_CREDENTIAL_KEY", ENCRYPTION_KEY)
    monkeypatch.setenv("FD_MCP_CALLER_KEY", "")


def _concept(session, code="gdp"):
    c = Concept(code=code, entity_type="country", frequency="yearly", unit="USD", verified=True)
    session.add(c)
    session.commit()
    return c


# --- 2.1 / 2.4 storage ---------------------------------------------------------


def test_keys_are_isolated_per_caller(session):
    bind_provider_key(session, "caller-a", "paid-api", "sk-a")
    bind_provider_key(session, "caller-b", "paid-api", "sk-b")
    assert get_provider_key(session, "caller-a", "paid-api") == "sk-a"
    assert get_provider_key(session, "caller-b", "paid-api") == "sk-b"
    assert get_provider_key(session, "caller-c", "paid-api") is None
    assert [r["provider"] for r in list_provider_keys(session, "caller-a")] == ["paid-api"]


def test_dump_does_not_contain_plaintext_key(session):
    bind_provider_key(session, "caller-a", "paid-api", "sk-literal-secret")
    dump = session.execute(text("select ciphertext from provider_credentials")).scalar()
    assert "sk-literal-secret" not in dump
    assert json.loads(dump)["algorithm"] == "AES-256-GCM"


def test_unbind_removes_only_that_callers_key(session):
    bind_provider_key(session, "caller-a", "paid-api", "sk-a")
    bind_provider_key(session, "caller-b", "paid-api", "sk-b")
    unbind_provider_key(session, "caller-a", "paid-api")
    assert get_provider_key(session, "caller-a", "paid-api") is None
    assert get_provider_key(session, "caller-b", "paid-api") == "sk-b"


def test_encryption_key_missing_fails_closed(session, monkeypatch):
    monkeypatch.delenv("FD_PROVIDER_CREDENTIAL_KEY")
    with pytest.raises(Exception, match="FD_PROVIDER_CREDENTIAL_KEY"):
        bind_provider_key(session, "caller-a", "paid-api", "sk-a")


def test_ciphertext_moved_to_another_caller_fails(session):
    bind_provider_key(session, "caller-a", "paid-api", "sk-a")
    row = session.query(ProviderCredential).filter_by(caller_key="caller-a").one()
    row.caller_key = "caller-b"  # copy without re-encrypting
    session.commit()
    with pytest.raises(Exception, match="failed authentication"):
        get_provider_key(session, "caller-b", "paid-api")


# --- 2.2 / 2.3 single injection point ------------------------------------------


def test_unbound_user_credential_raises_needs_key_binding(session, monkeypatch):
    from fd_open_data_mcp.fetch import runner

    monkeypatch.setitem(runner.RUNNERS, "paid-api", lambda c, p: "ok")
    with pytest.raises(NeedsKeyBinding) as exc:
        runner.run_upstream("paid-api", "f", {}, credential="user",
                            caller_key="caller-a", session=session)
    assert exc.value.code == "needs_key_binding"
    assert exc.value.provider_name == "paid-api"


def test_bound_user_credential_is_injected_at_chokepoint(session, monkeypatch):
    from fd_open_data_mcp.fetch import runner
    from fd_open_data_mcp.provider_credentials import bound_secret

    bind_provider_key(session, "caller-a", "paid-api", "sk-a")
    seen = []
    monkeypatch.setitem(runner.RUNNERS, "paid-api",
                        lambda c, p: seen.append(bound_secret()) or "ok")
    runner.run_upstream("paid-api", "f", {}, credential="user",
                        caller_key="caller-a", session=session)
    assert seen == ["sk-a"]
    # Hub credential never reads the BYOK table.
    runner.run_upstream("paid-api", "f", {}, credential="hub",
                        caller_key="caller-a", session=session)
    assert seen == ["sk-a", None]


def test_dispatch_surfaces_needs_key_binding_without_failover(session, monkeypatch):
    import fd_open_data_mcp.fetch.dispatch as d

    c = _concept(session)
    src = Source(name="paid-api", label="Paid", credential="user")
    fn = Function(source=src, command="f", verified=True)
    session.add_all([src, fn])
    session.commit()
    monkeypatch.setattr(d, "rank_sources_for_concept", lambda *a, **k: [{"source": "paid-api"}])
    monkeypatch.setattr(d, "resolve_identifier", lambda *a, **k: "X")
    monkeypatch.setattr(d, "_bindings_for_source", lambda *a, **k: [(None, fn)])
    monkeypatch.setattr(d, "record_fetch_outcome", lambda *a, **k: None)
    monkeypatch.setattr(d, "_caller_key", lambda: "caller-a")

    out = d.dispatch_one(session, c.id, "country", 3, "2024-12-31")
    assert out["error"] == "needs_key_binding"
    assert out["provider"] == "paid-api"


# --- 3.1 placement dispatch ----------------------------------------------------


def _bind_dispatch(monkeypatch, src, fn):
    import fd_open_data_mcp.fetch.dispatch as d
    from types import SimpleNamespace

    # _extract_value reads binding.column.name; the placement tests do not care
    # about column identity, only which execution path ran.
    binding = SimpleNamespace(column=SimpleNamespace(name="value"))
    monkeypatch.setattr(d, "rank_sources_for_concept", lambda *a, **k: [{"source": src.name}])
    monkeypatch.setattr(d, "resolve_identifier", lambda *a, **k: "X")
    monkeypatch.setattr(d, "_bindings_for_source", lambda *a, **k: [(binding, fn)])
    monkeypatch.setattr(d, "record_fetch_outcome", lambda *a, **k: None)
    monkeypatch.setattr(d, "promote_on_sample", lambda *a, **k: None)
    monkeypatch.setattr(d, "_caller_key", lambda: "caller-a")
    return d


def test_cloud_provider_runs_in_process(session, monkeypatch):
    c = _concept(session)
    src = Source(name="cloud-api", label="Cloud")
    fn = Function(source=src, command="f", verified=True)
    session.add_all([src, fn])
    session.commit()
    d = _bind_dispatch(monkeypatch, src, fn)
    calls = []

    def fake_fetch(source, command, params, **kw):
        calls.append((source, kw))
        return {"value": "42"}

    monkeypatch.setattr(d, "instrumented_fetch", fake_fetch)
    monkeypatch.setattr(d, "_extract_value", lambda *a, **k: 42)
    monkeypatch.setattr(d, "_declared_unit", lambda *a, **k: "USD")

    out = d.dispatch_one(session, c.id, "country", 3, "2024-12-31")
    assert out["value"] == 42 and out["from_cache"] is False
    assert calls[0][0] == "cloud-api"
    assert calls[0][1]["credential"] == "hub"


def test_edge_provider_is_never_called_by_hub(session, monkeypatch):
    c = _concept(session)
    src = Source(name="edge-api", label="Edge", placement="edge")
    fn = Function(source=src, command="f", verified=True)
    session.add_all([src, fn])
    session.commit()
    d = _bind_dispatch(monkeypatch, src, fn)
    called = []
    monkeypatch.setattr(d, "instrumented_fetch",
                        lambda *a, **k: called.append(a) or {"value": "1"})

    out = d.dispatch_one(session, c.id, "country", 3, "2024-12-31")
    assert out["error"] == "edge_unreachable"
    assert called == []


def test_edge_delivered_value_is_consumed(session, monkeypatch):
    c = _concept(session)
    src = Source(name="edge-api", label="Edge", placement="edge")
    fn = Function(source=src, command="f", verified=True)
    session.add_all([src, fn])
    session.commit()
    write_cache(session, c.id, "country", 3, "2024-12-31", "7", "USD", "edge-api")
    d = _bind_dispatch(monkeypatch, src, fn)

    out = d.dispatch_one(session, c.id, "country", 3, "2024-12-31", source="edge-api")
    # Fresh delivered rows are served by the same cache read the cloud path
    # uses; the placement branch only matters when the row is absent/stale.
    assert out["value"] == 7 and out["source_used"] == "edge-api"
    assert out["from_cache"] is True


def test_edge_reports_no_data_distinctly(session, monkeypatch):
    c = _concept(session)
    src = Source(name="edge-api", label="Edge", placement="edge")
    fn = Function(source=src, command="f", verified=True)
    session.add_all([src, fn, EdgeProviderState(provider_name="edge-api", last_outcome="no_data")])
    session.commit()
    d = _bind_dispatch(monkeypatch, src, fn)

    out = d.dispatch_one(session, c.id, "country", 3, "2024-12-31")
    assert out["error"] == "no data"
    assert out["error"] != "edge_unreachable"


# --- 3.3 same-shape observations ------------------------------------------------


def test_cloud_and_edge_write_the_same_row_shape(session, monkeypatch):
    c = _concept(session)
    cloud = Source(name="cloud-api", label="Cloud")
    edge = Source(name="edge-api", label="Edge", placement="edge")
    session.add_all([cloud, edge])
    session.commit()

    write_cache(session, c.id, "country", 3, "2024-01-01", "42", "USD", "cloud-api")
    edge_rest_write(session, c, "edge-api", "2024-01-01", "42")

    rows = {}
    for name in ("cloud-api", "edge-api"):
        obs = read_cache(session, c.id, "country", 3, "2024-01-01", source=name)
        rows[name] = {k: getattr(obs, k) for k in
                      ("concept_id", "entity_type", "entity_id", "date",
                       "granularity", "value", "unit", "source_used")}
    assert rows["cloud-api"].keys() == rows["edge-api"].keys()
    assert rows["cloud-api"]["value"] == rows["edge-api"]["value"] == "42"
    assert rows["cloud-api"]["unit"] == rows["edge-api"]["unit"] == "USD"


def edge_rest_write(session, concept, provider, date, value):
    from fd_open_data_mcp.edge.rest import app

    client = TestClient(app)
    token = pairing.issue_pairing_token(session, provider)["token"]
    key = client.post("/edge/pair", json={"token": token}).json()["key"]
    resp = client.post("/edge/observations", headers={"X-FD-Edge-Key": key}, json={
        "provider": provider, "status": "ok",
        "observations": [{"concept_id": concept.id, "entity_type": "country",
                          "entity_id": 3, "date": date, "value": value, "unit": "USD"}],
    })
    assert resp.status_code == 200 and resp.json()["written"] == 1


# --- 4.1-4.3 pairing / revocation ----------------------------------------------


def test_pairing_token_is_one_time(session):
    token = pairing.issue_pairing_token(session, "edge-api")["token"]
    first = pairing.redeem_pairing_token(session, token)
    assert first["key"].startswith("fwk_")
    with pytest.raises(pairing.EdgeAuthError, match="already used"):
        pairing.redeem_pairing_token(session, token)
    # The key from the successful pairing is unaffected by the failed replay.
    assert pairing.verify_connector_key(session, first["key"]).revoked_at is None


def test_revocation_is_immediate(session):
    key = pairing.redeem_pairing_token(
        session, pairing.issue_pairing_token(session, "edge-api")["token"])["key"]
    row = pairing.verify_connector_key(session, key)
    pairing.revoke_connector_key(session, row.id)
    with pytest.raises(pairing.EdgeAuthError):
        pairing.verify_connector_key(session, key)


def test_revoked_key_cannot_post_observations(session):
    from fd_open_data_mcp.edge.rest import app

    c = _concept(session)
    src = Source(name="edge-api", label="Edge", placement="edge")
    session.add(src)
    session.commit()
    client = TestClient(app)
    key = client.post("/edge/pair",
                      json={"token": pairing.issue_pairing_token(session, "edge-api")["token"]}
                      ).json()["key"]
    row = pairing.verify_connector_key(session, key)
    pairing.revoke_connector_key(session, row.id)
    resp = client.post("/edge/observations", headers={"X-FD-Edge-Key": key}, json={
        "provider": "edge-api", "status": "ok",
        "observations": [{"concept_id": c.id, "entity_type": "country",
                          "entity_id": 3, "date": "2024-01-01", "value": "1"}],
    })
    assert resp.status_code == 401


def test_failure_report_does_not_write_observations(session):
    from fd_open_data_mcp.edge.rest import app

    c = _concept(session)
    src = Source(name="edge-api", label="Edge", placement="edge")
    session.add(src)
    session.commit()
    client = TestClient(app)
    key = client.post("/edge/pair",
                      json={"token": pairing.issue_pairing_token(session, "edge-api")["token"]}
                      ).json()["key"]
    resp = client.post("/edge/observations", headers={"X-FD-Edge-Key": key}, json={
        "provider": "edge-api", "status": "edge_unreachable",
        "error": "customer db refused connection", "observations": [],
    })
    assert resp.status_code == 200 and resp.json()["written"] == 0
    state = session.query(EdgeProviderState).filter_by(provider_name="edge-api").one()
    assert state.last_outcome == "edge_unreachable"
    assert read_cache(session, c.id, "country", 3, "2024-01-01") is None


def test_runner_reports_failure_and_never_posts_empty_success():
    from fd_open_data_mcp.edge.runner import EdgeRunFailed, run_and_post

    posts = []

    def fake_post(url, payload, headers=None, timeout=0):
        posts.append(payload)
        return {"ok": True}

    import fd_open_data_mcp.edge.runner as r
    original = r._post
    r._post = fake_post
    try:
        def boom(command, params):
            raise RuntimeError("customer source down")

        with pytest.raises(EdgeRunFailed):
            run_and_post("http://hub", "fwk_x", "edge-api", boom, "f", {}, lambda x: [])
        assert posts[0]["status"] == "edge_unreachable"
        assert posts[0]["observations"] == []
    finally:
        r._post = original


def test_runner_treats_rejected_batch_as_delivery_failure():
    """A 207 body is not a delivered batch: urllib returns it like a success."""
    import fd_open_data_mcp.edge.runner as r

    def fake_post(url, payload, headers=None, timeout=0):
        return {"accepted": False, "written": 0, "dropped": 2,
                "error": "write_rejected"}

    original = r._post
    r._post = fake_post
    try:
        with pytest.raises(r.EdgeDeliveryRejected) as exc:
            r.run_and_post("http://hub", "fwk_x", "edge-api",
                           lambda c, p: 1, "f", {}, lambda x: [{"a": 1}, {"b": 2}])
        assert exc.value.payload["error"] == "write_rejected"
    finally:
        r._post = original


def test_runner_treats_partial_write_as_delivery_failure():
    import fd_open_data_mcp.edge.runner as r

    original = r._post
    r._post = lambda *a, **k: {"accepted": False, "written": 1, "dropped": 1,
                               "error": "partial_write"}
    try:
        with pytest.raises(r.EdgeDeliveryRejected):
            r.run_and_post("http://hub", "fwk_x", "edge-api",
                           lambda c, p: 1, "f", {}, lambda x: [{"a": 1}, {"b": 2}])
    finally:
        r._post = original


def test_runner_accepts_no_data_without_raising():
    """The hub answers no_data with accepted=False; that is not a rejection."""
    import fd_open_data_mcp.edge.runner as r

    original = r._post
    r._post = lambda *a, **k: {"accepted": False, "written": 0}
    try:
        body = r.run_and_post("http://hub", "fwk_x", "edge-api",
                              lambda c, p: 1, "f", {}, lambda x: [])
        assert body["written"] == 0
    finally:
        r._post = original


def test_cli_re_pair_key_issues_provider_bound_token(session):
    from click.testing import CliRunner

    from fd_open_data_mcp.cli import cli

    result = CliRunner().invoke(cli, ["re-pair-key", "--provider", "edge-a",
                                      "--email", "ops@example.com"])
    assert result.exit_code == 0, result.output
    token = json.loads(result.output)["token"]
    assert token.startswith("fwp_")
    key = pairing.redeem_pairing_token(session, token, label="ops@example.com")["key"]
    assert pairing.verify_connector_key(session, key).provider_name == "edge-a"


def test_pair_stores_the_key_0600(tmp_path, monkeypatch):
    import stat
    import fd_open_data_mcp.edge.runner as r

    monkeypatch.setattr(r, "_post", lambda *a, **k: {"key": "fwk_once"})
    path = r.pair("http://hub", "fwp_t", key_path=tmp_path / "key")
    assert path.read_text() == "fwk_once"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_read_without_encryption_key_fails_closed(session, monkeypatch):
    bind_provider_key(session, "caller-a", "paid-api", "sk-a")
    monkeypatch.delenv("FD_PROVIDER_CREDENTIAL_KEY")
    with pytest.raises(Exception, match="FD_PROVIDER_CREDENTIAL_KEY"):
        get_provider_key(session, "caller-a", "paid-api")


def test_registration_persists_provider_declarations(session):
    from fd_open_data_protocol.schema import DatasourceManifest

    from fd_open_data_mcp.catalog.register import register_datasource

    manifest = DatasourceManifest(
        name="edge-paid", label="Edge Paid", placement="edge", credential="user",
        functions=[{"command": "f", "columns": []}])
    register_datasource(manifest, session)
    src = session.query(Source).filter_by(name="edge-paid").one()
    assert (src.placement, src.credential, src.provider_kind) == ("edge", "user", "data")


# --- 3.1 negative arms on a REAL env-reading runner (edgar) --------------------
#
# The pipe test above only proves the ContextVar carries the key; it uses a fake
# runner and would stay green even if no real runner ever read bound_secret().
# These drive run_edgar, which reads a process-global identity, so they fail on
# the old one-shot latch (first caller's identity welded into the process).

def _fake_edgar(monkeypatch):
    import sys
    import types
    from fd_open_data_mcp.fetch import runner

    calls: list[str] = []
    fake = types.ModuleType("edgar")
    fake.set_identity = calls.append
    fake.probe = lambda **p: "ok"
    monkeypatch.setitem(sys.modules, "edgar", fake)
    monkeypatch.setattr(runner, "_EDGAR_IDENTITY_APPLIED", None)
    return calls


def test_edgar_uses_each_callers_bound_key_no_bleed(session, monkeypatch):
    """Two callers with different bound keys: the second call must not carry the
    first caller's SEC identity (old latch leaked caller 1 to caller 2)."""
    from fd_open_data_mcp.fetch import runner

    calls = _fake_edgar(monkeypatch)
    monkeypatch.setenv("EDGAR_IDENTITY", "hub@example.com")
    bind_provider_key(session, "caller-a", "edgar", "a@example.com")
    bind_provider_key(session, "caller-b", "edgar", "b@example.com")

    runner.run_upstream("edgar", "probe", {}, credential="user",
                        caller_key="caller-a", session=session)
    runner.run_upstream("edgar", "probe", {}, credential="user",
                        caller_key="caller-b", session=session)

    assert calls == ["a@example.com", "b@example.com"]


def test_edgar_bound_key_beats_env_and_hub_falls_back(session, monkeypatch):
    """bound key wins over env; a later hub call resets to env (no weld)."""
    from fd_open_data_mcp.fetch import runner

    calls = _fake_edgar(monkeypatch)
    monkeypatch.setenv("EDGAR_IDENTITY", "hub@example.com")
    bind_provider_key(session, "caller-a", "edgar", "a@example.com")

    runner.run_upstream("edgar", "probe", {}, credential="user",
                        caller_key="caller-a", session=session)
    runner.run_upstream("edgar", "probe", {}, credential="hub",
                        caller_key="caller-a", session=session)

    assert calls == ["a@example.com", "hub@example.com"]


def test_edgar_user_without_binding_raises_and_never_reads_env(session, monkeypatch):
    """credential=user with no bound key: NeedsKeyBinding, not an env fallback."""
    from fd_open_data_mcp.fetch import runner

    calls = _fake_edgar(monkeypatch)
    monkeypatch.setenv("EDGAR_IDENTITY", "hub@example.com")

    with pytest.raises(NeedsKeyBinding):
        runner.run_upstream("edgar", "probe", {}, credential="user",
                            caller_key="caller-unbound", session=session)
    assert calls == [], "env identity must not be used to fake a successful BYOK call"


def test_edgar_hub_path_still_works(session, monkeypatch):
    """Positive arm: no BYOK, the pre-change env behavior is unchanged."""
    from fd_open_data_mcp.fetch import runner

    calls = _fake_edgar(monkeypatch)
    monkeypatch.setenv("EDGAR_IDENTITY", "hub@example.com")

    assert runner.run_upstream("edgar", "probe", {}, credential="hub",
                               caller_key="caller-a", session=session) == "ok"
    assert calls == ["hub@example.com"]


# --- edge key bound to one provider / honest dropped accounting ---------------


def _pair(client, session, provider):
    token = pairing.issue_pairing_token(session, provider)["token"]
    return client.post("/edge/pair", json={"token": token}).json()["key"]


def _obs(client, key, provider, concept_id, date="2024-01-01"):
    return client.post("/edge/observations", headers={"X-FD-Edge-Key": key}, json={
        "provider": provider, "status": "ok",
        "observations": [{"concept_id": concept_id, "entity_type": "country",
                          "entity_id": 3, "date": date, "value": "1"}],
    })


def test_key_can_only_write_its_paired_provider(session):
    from fd_open_data_mcp.edge.rest import app

    c = _concept(session)
    session.add_all([Source(name="edge-a", label="A", placement="edge"),
                     Source(name="edge-b", label="B", placement="edge")])
    session.commit()
    client = TestClient(app)
    key = _pair(client, session, "edge-a")

    resp = _obs(client, key, "edge-b", c.id)
    assert resp.status_code == 403
    assert resp.json()["error"] == "provider_mismatch"
    assert read_cache(session, c.id, "country", 3, "2024-01-01",
                      source="edge-b") is None
    assert _obs(client, key, "edge-a", c.id).status_code == 200


def test_legacy_unbound_key_fails_closed(session):
    from fd_open_data_mcp.edge.rest import app

    c = _concept(session)
    session.add(Source(name="edge-a", label="A", placement="edge"))
    session.commit()
    raw = pairing._plain(pairing.KEY_PREFIX)
    session.add(EdgeConnectorKey(key_hash=pairing._hash(raw)))
    session.commit()

    resp = _obs(TestClient(app), raw, "edge-a", c.id)
    assert resp.status_code == 403
    assert resp.json()["error"] == "key_not_bound"


@pytest.mark.parametrize("stores,written,error", [
    ((None,), 0, "write_rejected"),
    ((object(), None), 1, "partial_write"),
])
def test_dropped_observations_are_not_accepted(session, monkeypatch,
                                               stores, written, error):
    from fd_open_data_mcp.edge import rest as edge_rest

    c = _concept(session)
    session.add(Source(name="edge-a", label="A", placement="edge"))
    session.commit()
    results = iter(stores)
    monkeypatch.setattr(edge_rest, "write_cache", lambda *a, **k: next(results))
    client = TestClient(edge_rest.app)
    key = _pair(client, session, "edge-a")

    n = len(stores)
    resp = client.post("/edge/observations", headers={"X-FD-Edge-Key": key}, json={
        "provider": "edge-a", "status": "ok",
        "observations": [{"concept_id": c.id, "entity_type": "country",
                          "entity_id": 3, "date": f"2024-01-0{i + 1}",
                          "value": "1"} for i in range(n)],
    })
    body = resp.json()
    assert resp.status_code == 207
    assert body["accepted"] is False
    assert (body["written"], body["dropped"], body["error"]) == (written, n - written, error)
    state = session.query(EdgeProviderState).filter_by(provider_name="edge-a").one()
    assert state.last_outcome == "write_failed"


def test_pairing_redeem_is_atomic_across_stale_readers(session):
    from fd_open_data_mcp import db as dbmod
    from fd_open_data_mcp.models import EdgePairingToken

    token = pairing.issue_pairing_token(session, "edge-a")["token"]
    stale = dbmod.get_database().get_session()
    try:
        # Preload the still-unused row into the second session's identity map
        # and KEEP the reference (the map is weak; GC would refresh it). Both
        # redeemers then pass the "unused" check — only one may claim it.
        held = stale.query(EdgePairingToken).filter_by(
            token_hash=pairing._hash(token)).one()
        assert held.used_at is None
        pairing.redeem_pairing_token(session, token)
        with pytest.raises(pairing.EdgeAuthError, match="already used"):
            pairing.redeem_pairing_token(stale, token)
        assert session.query(EdgeConnectorKey).count() == 1
    finally:
        stale.close()
