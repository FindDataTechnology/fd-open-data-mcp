"""Thin edge runner: run one provider call, post the result to the hub.

Deliberately not built on ``fd-wire/connector`` (design D1): that runner is bound
to ``Dataset``/``DatasetRow`` and the SyncChunk/SyncCommit pipeline, and pulling
it in would create a parallel push path. This runner reuses the *discipline*
(one-time pairing, outbound only, no source credential in the cloud) and is
otherwise a fetch + POST.

Failure is explicit: an exception (or an unreachable hub) posts/raises
``edge_unreachable`` and never sends an empty list as if the period had no data.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Optional

KEY_PATH = Path.home() / ".fd-edge" / "key"


class EdgeRunFailed(RuntimeError):
    """The customer-side call could not run (source unreachable, no provider)."""


class EdgeUnreachable(RuntimeError):
    """The hub could not be reached; observations were not delivered."""


class EdgeDeliveryRejected(RuntimeError):
    """The hub answered but refused to store the batch (partial_write/write_rejected).

    Do not record the run as delivered. Rows dropped by the retention contract
    are dropped again on an identical retry; inspect the payload before
    re-running rather than retrying blindly.
    """

    def __init__(self, payload: dict) -> None:
        self.payload = payload
        super().__init__(
            f"hub rejected delivery: {payload.get('error')} "
            f"(written={payload.get('written')}, dropped={payload.get('dropped')})")


def _post(url: str, payload: dict, headers: Optional[dict] = None,
          timeout: float = 20.0) -> dict:
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", **(headers or {})}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8") or "{}")
    except (urllib.error.URLError, OSError) as exc:
        raise EdgeUnreachable(f"hub unreachable at {url}: {exc}") from exc


def pair(hub_url: str, token: str, key_path: Path = KEY_PATH) -> Path:
    """Redeem a one-time token and store the long key 0600. Never logs the key."""
    out = _post(f"{hub_url.rstrip('/')}/edge/pair", {"token": token})
    key = out["key"]
    key_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(key)
    return key_path


def load_key(key_path: Path = KEY_PATH) -> str:
    return key_path.read_text(encoding="utf-8").strip()


def run_task(provider: Callable[[str, dict], Any], command: str, params: dict,
             to_observations: Callable[[Any], list[dict]]) -> list[dict]:
    """Run the provider once and translate its result into observation rows."""
    try:
        result = provider(command, params)
    except Exception as exc:  # noqa: BLE001 - explicit failure, never silent empty
        raise EdgeRunFailed(f"provider {command} failed: {exc}") from exc
    rows = list(to_observations(result) or [])
    return rows


def run_and_post(hub_url: str, key: str, provider_name: str,
                 provider: Callable[[str, dict], Any], command: str, params: dict,
                 to_observations: Callable[[Any], list[dict]]) -> dict:
    """One execution: run -> POST. Failure is reported as edge_unreachable."""
    headers = {"X-FD-Edge-Key": key}
    try:
        rows = run_task(provider, command, params, to_observations)
    except EdgeRunFailed as exc:
        _post(f"{hub_url.rstrip('/')}/edge/observations",
              {"provider": provider_name, "status": "edge_unreachable",
               "observations": [], "error": str(exc)}, headers)
        raise
    result = _post(f"{hub_url.rstrip('/')}/edge/observations",
                   {"provider": provider_name,
                    "status": "ok" if rows else "no_data",
                    "observations": rows}, headers)
    # HTTP 207 (partial) and 200-with-error both come back as a parsed body;
    # urllib only raises on >=400, so a refused batch would otherwise look sent.
    if rows and (result.get("accepted") is False or result.get("error")):
        raise EdgeDeliveryRejected(result)
    return result
