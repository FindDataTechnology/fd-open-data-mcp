"""Intake owner must come from the configured identity, not the caller.

fix-intake-owner-identity: a shared bearer carries no customer identity, so the
deployment pins the tenant via FD_INTAKE_OWNER_*; tools reject any other owner.
"""
from __future__ import annotations

import asyncio
import json

import pytest

from fd_open_data_mcp.intake import (
    OwnerIdentityError, list_crawl_tasks, resolve_intake_owner, submit_crawl_task,
)


def test_matching_owner_passes(monkeypatch):
    monkeypatch.setenv("FD_INTAKE_OWNER_KIND", "wire")
    monkeypatch.setenv("FD_INTAKE_OWNER_ID", "customer-a")
    assert resolve_intake_owner("wire", "customer-a") == ("wire", "customer-a")


def test_foreign_owner_is_rejected(monkeypatch):
    monkeypatch.setenv("FD_INTAKE_OWNER_KIND", "wire")
    monkeypatch.setenv("FD_INTAKE_OWNER_ID", "customer-a")
    with pytest.raises(OwnerIdentityError):
        resolve_intake_owner("wire", "customer-b")


def test_unconfigured_identity_fails_closed(monkeypatch):
    monkeypatch.delenv("FD_INTAKE_OWNER_KIND", raising=False)
    monkeypatch.delenv("FD_INTAKE_OWNER_ID", raising=False)
    monkeypatch.delenv("FD_INTAKE_OWNER_IDS", raising=False)
    with pytest.raises(OwnerIdentityError):
        resolve_intake_owner("wire", "customer-a")


def test_allow_list_permits_several_internal_owners(monkeypatch):
    monkeypatch.delenv("FD_INTAKE_OWNER_KIND", raising=False)
    monkeypatch.delenv("FD_INTAKE_OWNER_ID", raising=False)
    monkeypatch.setenv(
        "FD_INTAKE_OWNER_IDS",
        "internal:acceptance, internal:livecrawl ,internal:calltest")

    for owner_id in ("acceptance", "livecrawl", "calltest"):
        assert resolve_intake_owner("internal", owner_id) == ("internal", owner_id)

    with pytest.raises(OwnerIdentityError):
        resolve_intake_owner("internal", "someone-else")
    with pytest.raises(OwnerIdentityError):
        resolve_intake_owner("wire", "acceptance")


def test_malformed_allow_list_fails_closed(monkeypatch):
    monkeypatch.delenv("FD_INTAKE_OWNER_KIND", raising=False)
    monkeypatch.delenv("FD_INTAKE_OWNER_ID", raising=False)
    monkeypatch.setenv("FD_INTAKE_OWNER_IDS", "internal")
    with pytest.raises(OwnerIdentityError):
        resolve_intake_owner("internal", "acceptance")


def test_empty_allow_list_fails_closed(monkeypatch):
    monkeypatch.delenv("FD_INTAKE_OWNER_KIND", raising=False)
    monkeypatch.delenv("FD_INTAKE_OWNER_ID", raising=False)
    monkeypatch.setenv("FD_INTAKE_OWNER_IDS", "  ")
    with pytest.raises(OwnerIdentityError):
        resolve_intake_owner("internal", "acceptance")


def test_crawl_tasks_limit_is_capped(session):
    for i in range(3):
        submit_crawl_task(session, owner_kind="internal", owner_id="team-a",
                          target_spec={"url_template": f"https://example.com/{i}"})
    session.commit()

    assert len(list_crawl_tasks(session, owner_kind="internal",
                                owner_id="team-a", limit=0)) == 1
    assert len(list_crawl_tasks(session, owner_kind="internal",
                                owner_id="team-a", limit=10_000_000)) == 3


def _call_tool(name: str, arguments: dict):
    from _tool_support import call_internal

    return call_internal(name, arguments)


def _payload(result):
    if isinstance(result, (dict, list)):
        return result
    if result.structured_content is not None:
        data = result.structured_content
        if isinstance(data, dict) and set(data) == {"result"}:
            data = data["result"]
        return data
    return json.loads(result.content[0].text)


def test_tool_forbids_foreign_owner(session, monkeypatch):
    monkeypatch.setenv("FD_INTAKE_OWNER_KIND", "wire")
    monkeypatch.setenv("FD_INTAKE_OWNER_ID", "customer-a")

    payload = _payload(_call_tool(
        "crawl_tasks", {"owner_kind": "wire", "owner_id": "customer-b"}))
    assert payload["error"] == "forbidden"


def test_tool_serves_the_configured_owner(session, monkeypatch):
    monkeypatch.setenv("FD_INTAKE_OWNER_KIND", "wire")
    monkeypatch.setenv("FD_INTAKE_OWNER_ID", "customer-a")

    result = _call_tool(
        "crawl_tasks", {"owner_kind": "wire", "owner_id": "customer-a"})
    assert _payload(result) == []
