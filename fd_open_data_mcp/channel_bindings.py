"""Resolve a user's notification channels (notification-channel-binding, consumer side).

notify resolves ``owner → [(binding_id, chat_key, name)]`` via a **platform
channel-index endpoint** (served by 壹座/facet, which own ``bot_channels`` +
the owner→binding index). fd-open-data-mcp does not store the index; it reads it
over ``FD_CHANNEL_INDEX_URL`` (Bearer ``FD_CHANNEL_INDEX_TOKEN``).

ships-dark: no URL configured ⇒ returns [] ⇒ notify records ``skipped:not_bound``
(never guesses, never sends into someone else's chat).
"""
from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request


def _default_get(url: str, headers: dict) -> dict:
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode() or "{}")


def resolve_owner_channels(owner_kind: str, owner_id: str, *, http_get=None) -> list[dict]:
    """Return the owner's declared IM channels as notify-shaped dicts.

    Each: ``{"channel": "im", "binding_id": ..., "chat_key": ..., "name": ...}``.
    Empty when the index is unconfigured, the owner has no binding, or the index
    call fails (fail-closed: a notification is skipped, never misrouted).
    """
    base = os.environ.get("FD_CHANNEL_INDEX_URL", "").rstrip("/")
    if not base:
        return []
    token = os.environ.get("FD_CHANNEL_INDEX_TOKEN", "")
    query = urllib.parse.urlencode({"owner_kind": owner_kind, "owner_id": owner_id})
    url = f"{base}?{query}"
    http_get = http_get or _default_get
    try:
        body = http_get(url, {"Authorization": "Bearer " + token} if token else {})
    except Exception:  # noqa: BLE001 — index down ⇒ skip, never misroute
        return []
    items = body.get("channels") if isinstance(body, dict) else body
    out = []
    for ch in items or []:
        if not isinstance(ch, dict):
            continue
        bid = ch.get("binding_id") or ch.get("bindingId")
        chat = ch.get("chat_key") or ch.get("chatKey")
        if bid and chat:
            out.append({"channel": "im", "binding_id": bid, "chat_key": chat,
                        "name": ch.get("name")})
    return out
