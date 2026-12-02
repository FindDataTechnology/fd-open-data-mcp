"""Hermetic four-state tests for the proxy egress chain probe (self-serve-crawl-intake 3.4).

Verdicts come from the forwarder's native responses, so a fake request callable
stands in for the network: an unreachable forwarder must read as cannot-judge,
never as ok.
"""
from __future__ import annotations

from fd_open_data_mcp.probe import egress_chain as probe

OK_HEALTH = {"status": 200, "body": {"status": "ok", "db": "ok", "redis": "ok", "providers": 5}}
OK_PROVIDERS = {"status": 200, "body": [
    {"name": "gost-mesh", "address_count": 6},
    {"name": "mihomo", "address_count": 24},
]}
OK_ACQUIRE = {"status": 200, "body": {
    "upstream_url": "http://u:p@100.64.0.4:30080", "addr_id": 11, "provider": "gost-mesh"}}


def _responses(overrides=None, release=None):
    table = {"/health": OK_HEALTH, "/providers": OK_PROVIDERS,
             "/acquire": OK_ACQUIRE, "/release": {"status": 200, "body": {"ok": True}}}
    table.update(overrides or {})
    if release is not None:
        table["/release"] = release
    calls = []

    def request(base, path, payload=None, token=None):
        calls.append((path, payload))
        return table[path]

    return request, calls


def test_collect_classify_ok_releases_lease():
    req, calls = _responses(release={"status": 200, "body": {"ok": True}})
    ev = probe.collect_evidence("http://fw:8080", request=req)
    rc, verdict = probe.classify(ev)
    assert rc == 0, verdict
    assert ev["acquire"]["body"]["upstream_url"] == "http://***@100.64.0.4:30080"
    release = dict(calls)["/release"]
    assert release["addr_id"] == 11 and release["outcome"] == "ok"


def test_unreachable_forwarder_is_cannot_judge_not_ok():
    def request(base, path, payload=None, token=None):
        return {"error": "URLError: connection refused"}

    ev = probe.collect_evidence("http://fw:8080", request=request)
    assert probe.classify(ev)[0] == 2


def test_no_forwarder_configured_is_not_electrified():
    ev = probe.collect_evidence("", request=lambda *a, **k: (_ for _ in ()).throw(AssertionError))
    rc, verdict = probe.classify(ev)
    assert rc == 3, verdict


def test_zero_addresses_is_not_electrified():
    req, _ = _responses({"/providers": {"status": 200, "body": [
        {"name": "gost-mesh", "address_count": 0}]}})
    ev = probe.collect_evidence("http://fw:8080", request=req)
    assert probe.classify(ev)[0] == 3


def test_degraded_health_is_violation():
    req, _ = _responses({"/health": {"status": 200, "body": {
        "status": "degraded", "db": "ok", "redis": "down", "providers": 5}}})
    ev = probe.collect_evidence("http://fw:8080", request=req)
    assert probe.classify(ev)[0] == 1


def test_no_selectable_upstream_is_violation():
    req, _ = _responses({"/acquire": {"status": 200, "body": {
        "upstream_url": None, "addr_id": None, "provider": None}}})
    ev = probe.collect_evidence("http://fw:8080", request=req)
    assert probe.classify(ev)[0] == 1


def test_release_rejected_is_violation():
    req, _ = _responses(release={"status": 500, "error": "HTTP 500: b'boom'"})
    ev = probe.collect_evidence("http://fw:8080", request=req)
    assert probe.classify(ev)[0] == 1


def test_acquire_unauthorized_is_cannot_judge():
    req, _ = _responses({"/acquire": {"status": 401, "error": "HTTP 401"}})
    ev = probe.collect_evidence("http://fw:8080", request=req)
    assert probe.classify(ev)[0] == 2


def test_health_non_200_is_cannot_judge():
    req, _ = _responses({"/health": {"status": 503, "error": "HTTP 503"}})
    ev = probe.collect_evidence("http://fw:8080", request=req)
    assert probe.classify(ev)[0] == 2
