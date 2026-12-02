"""Proxy egress chain probe (self-serve-crawl-intake 3.4).

Chain: crawler -> ``FD_PROXY_FORWARDER`` -> provider selection -> upstream exit.
The verdict is taken from the forwarder's own native responses (``GET /health``,
``GET /providers``, ``POST /acquire`` + ``/release``), never from a locally
assumed "proxy is configured" state. A forwarder that is unreachable is
``cannot-judge`` — it must never masquerade as ``ok``.

Exit codes (chain-electrification, four states that never masquerade):
  0 ok               forwarder healthy; /acquire selected an exit and /release took it
  1 violation        chain electrified (addresses exist) but a hop disagrees:
                     health degraded, no selectable upstream, release rejected
  2 cannot-judge     a native response is unreadable (unreachable/timeout/non-200)
  3 not-electrified  no forwarder configured (ships-dark) or zero proxy addresses

A successful ``/acquire`` reserves a concurrency slot; the probe immediately
``/release``s it with ``outcome=ok`` (the same contract the crawler uses), so it
leaves no circuit state behind.

Usage:
    FD_PROXY_FORWARDER=http://proxy-fw.scraw:8080 \\
        python -m fd_open_data_mcp.probe.egress_chain
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

PROBE_SOURCE = "chain-probe:egress"
TIMEOUT_SEC = 8.0


def _request(base: str, path: str, payload: dict | None = None,
             token: str | None = None) -> dict:
    """One native call against the forwarder; returns ``{status, body}`` or ``{error}``."""
    headers = {"Accept": "application/json"}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    if token:
        headers["X-Management-Token"] = token
    req = urllib.request.Request(
        f"{base}{path}", data=data, headers=headers,
        method="POST" if data is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as resp:
            return {"status": resp.status, "body": json.loads(resp.read() or b"null")}
    except urllib.error.HTTPError as e:
        return {"status": e.code, "error": f"HTTP {e.code}: {e.read()[:200]!r}"}
    except Exception as exc:  # noqa: BLE001 - any failure to read = cannot-judge
        return {"error": f"{type(exc).__name__}: {exc}"}


def _base() -> str:
    return (os.environ.get("FD_PROXY_FORWARDER") or "").rstrip("/")


def _redact_upstream(url):
    """Strip ``user:pass@`` from an upstream URL before it reaches the log."""
    if not isinstance(url, str) or "@" not in url:
        return url
    try:
        from urllib.parse import urlsplit, urlunsplit
        parts = urlsplit(url)
        host = parts.hostname or ""
        if parts.port:
            host += f":{parts.port}"
        return urlunsplit((parts.scheme, f"***@{host}", parts.path,
                           parts.query, parts.fragment))
    except ValueError:
        return "***"


def collect_evidence(base: str | None = None, request=_request) -> dict:
    """Drive the forwarder's native health/acquire path. Returns a JSON-able dict."""
    base = (base if base is not None else _base()).rstrip("/")
    ev: dict = {"configured": bool(base)}
    if not base:
        return ev
    token = os.environ.get("PROXY_CONTROL_TOKEN") or None

    ev["health"] = request(base, "/health")
    ev["providers"] = request(base, "/providers")
    acq = request(base, "/acquire", {"source": PROBE_SOURCE}, token=token)
    body = acq.get("body") or {}
    if acq.get("status") == 200 and body.get("addr_id") is not None:
        ev["release"] = request(base, "/release", {
            "source": PROBE_SOURCE,
            "addr_id": body.get("addr_id"),
            "provider": body.get("provider"),
            "outcome": "ok",
        }, token=token)
    # The upstream URL carries provider credentials; never print them.
    if isinstance(body, dict) and body.get("upstream_url"):
        body["upstream_url"] = _redact_upstream(body["upstream_url"])
    ev["acquire"] = acq
    return ev


def _address_count(providers) -> int | None:
    if not isinstance(providers, list):
        return None
    return sum(int(p.get("address_count") or 0)
               for p in providers if isinstance(p, dict))


def classify(ev: dict) -> tuple[int, str]:
    """Pure four-state verdict over collected evidence (unit-testable)."""
    if not ev.get("configured"):
        return 3, "not-electrified: no FD_PROXY_FORWARDER configured (ships-dark)"

    health = ev.get("health") or {}
    if health.get("status") != 200:
        return 2, (f"cannot-judge: forwarder /health unreadable "
                   f"({health.get('error') or 'HTTP ' + str(health.get('status'))})")
    hb = health.get("body") or {}
    if hb.get("status") != "ok":
        return 1, (f"violation: forwarder health degraded status={hb.get('status')!r} "
                   f"db={hb.get('db')!r} redis={hb.get('redis')!r}")

    providers = ev.get("providers") or {}
    if providers.get("status") != 200:
        return 2, (f"cannot-judge: /providers unreadable "
                   f"({providers.get('error') or 'HTTP ' + str(providers.get('status'))})")
    addr_count = _address_count(providers.get("body"))
    if addr_count == 0:
        return 3, "not-electrified: forwarder reachable but zero proxy addresses provisioned"

    acq = ev.get("acquire") or {}
    if acq.get("status") != 200:
        return 2, (f"cannot-judge: /acquire unreadable "
                   f"({acq.get('error') or 'HTTP ' + str(acq.get('status'))})")
    ab = acq.get("body") or {}
    if not ab.get("upstream_url"):
        return 1, (f"violation: /acquire selected no upstream "
                   f"(no healthy exit among {addr_count} addresses)")

    rel = ev.get("release")
    if rel is not None and rel.get("status") != 200:
        return 1, (f"violation: /release rejected the acquired lease "
                   f"({rel.get('error') or 'HTTP ' + str(rel.get('status'))})")

    return 0, (f"ok: {ab.get('provider')} addr={ab.get('addr_id')} selected + released; "
               f"health db={hb.get('db')} redis={hb.get('redis')} "
               f"providers={hb.get('providers')} addresses={addr_count}")


def main(argv: list[str]) -> int:
    evidence = collect_evidence()
    rc, verdict = classify(evidence)
    print(json.dumps({"verdict": verdict, "evidence": evidence},
                     ensure_ascii=False, indent=2, default=str))
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
