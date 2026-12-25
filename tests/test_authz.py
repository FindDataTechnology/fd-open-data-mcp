"""AI-native 授权层（ai-native-substrate W1）测试。

覆盖四层：
- `decide`（纯函数，deny 优先 / 未知 fail-closed）
- `GrantVerifier`（Ed25519 + JWKS 离线验签：正/反向、轮换、JWKS 挂掉沿用缓存）
- `server.GrantAuthMiddleware`（ASGI 网关：legacy bearer / grant / 回环 local）
- `authz.AuthzMiddleware`（FastMCP 中间件：按 grant 裁工具列表、拒绝即 ToolError、调用账本）
"""
from __future__ import annotations

import asyncio
import base64
import json
import types
import time

import jwt as pyjwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from fd_open_data_mcp import authz, wellknown
from fd_open_data_mcp.authz import (
    LEGACY_GRANT,
    LOCAL_GRANT,
    Grant,
    GrantVerificationError,
    GrantVerifier,
    decide,
)

KID = "fd-open-data-mcp:1"
ALL = frozenset(authz.all_scopes())


# ── helpers ─────────────────────────────────────────────────────────────────


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _keypair(kid: str = KID):
    priv = Ed25519PrivateKey.generate()
    pub = priv.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    jwk = {"kty": "OKP", "crv": "Ed25519", "kid": kid, "alg": "EdDSA", "use": "sig",
           "x": _b64url(pub)}
    return priv, {"keys": [jwk]}


def _token(priv, kid: str = KID, **overrides) -> str:
    now = int(time.time())
    claims = {
        "sub": "user:alice",
        "aud": authz.AUD_DEFAULT,
        "iss": authz.ISS_DEFAULT,
        "exp": now + 300,
        "iat": now,
        "scope": ["data:read"],
        "tenant": "t1",
        "run": "run-1",
        "jti": "j1",
        "act": {"sub": "agent:planner"},
    }
    claims.update(overrides)
    for k in [k for k, v in overrides.items() if v is None]:
        claims.pop(k)
    return pyjwt.encode(claims, priv, algorithm="EdDSA", headers={"kid": kid})


def _tables():
    tools = authz.tool_scopes()
    read_tools = [t for t, s in tools.items() if s == "data:read"]
    admin_tools = [t for t, s in tools.items() if s == "data:admin"]
    assert read_tools and admin_tools
    return read_tools, admin_tools


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in (
        "MCP_BEARER_TOKEN",
        authz.ENV_JWKS_URL,
        authz.ENV_AUD,
        authz.ENV_ISS,
        authz.ENV_LEDGER,
    ):
        monkeypatch.delenv(name, raising=False)
    authz._VERIFIER_CACHE.clear()
    yield
    authz._VERIFIER_CACHE.clear()


# ── decide ──────────────────────────────────────────────────────────────────


def test_decide_allows_when_grant_holds_required_scope():
    read_tools, _ = _tables()
    grant = Grant(sub="user:alice", scopes=frozenset({"data:read"}))
    d = decide(grant, read_tools[0])
    assert d.allowed and d.code == "ok" and d.required_scope == "data:read"


def test_decide_denies_unknown_tool_even_with_full_grant():
    d = decide(LOCAL_GRANT, "no_such_tool_xyz")
    assert not d.allowed and d.code == "unknown_tool"


def test_decide_denies_without_grant():
    read_tools, _ = _tables()
    d = decide(None, read_tools[0])
    assert not d.allowed and d.code == "no_grant"


def test_decide_scope_denied_when_grant_lacks_scope():
    _, admin_tools = _tables()
    grant = Grant(sub="user:alice", scopes=frozenset({"data:read"}))
    d = decide(grant, admin_tools[0])
    assert not d.allowed and d.code == "scope_denied" and d.required_scope == "data:admin"


def test_decide_fail_closed_on_unknown_scope(monkeypatch):
    monkeypatch.setattr(authz, "tool_scopes", lambda: {"weird_tool": "data:weird"})
    grant = Grant(sub="x", scopes=frozenset({"data:weird", "data:read"}))
    d = decide(grant, "weird_tool")
    assert not d.allowed and d.code == "unknown_scope"


# ── Grant.from_claims ───────────────────────────────────────────────────────


def test_grant_from_claims_accepts_space_separated_scope_and_act():
    g = Grant.from_claims(
        {"sub": "user:alice", "scope": "data:read data:admin", "act": None,
         "tenant": "t1", "run": "r1", "jti": "j", "exp": 123}
    )
    assert g.scopes == frozenset({"data:read", "data:admin"})
    assert g.sub == "user:alice" and g.tenant == "t1" and g.run == "r1" and g.exp == 123
    assert g.actor is None


def test_grant_from_claims_rejects_missing_sub_or_bad_scope():
    with pytest.raises(GrantVerificationError) as e:
        Grant.from_claims({"scope": ["data:read"]})
    assert e.value.code == "malformed_claims"
    with pytest.raises(GrantVerificationError) as e:
        Grant.from_claims({"sub": "u", "scope": 5})
    assert e.value.code == "malformed_claims"


# ── GrantVerifier ───────────────────────────────────────────────────────────


def _verifier():
    priv, jwks = _keypair()
    return priv, GrantVerifier(jwks=jwks)


def test_verify_ok_builds_grant_from_claims():
    priv, v = _verifier()
    g = v.verify(_token(priv))
    assert g.sub == "user:alice"
    assert g.scopes == frozenset({"data:read"})
    assert g.actor == "agent:planner"
    assert g.tenant == "t1" and g.run == "run-1" and g.jti == "j1"
    assert g.mode == "grant"


@pytest.mark.parametrize(
    ("override", "code"),
    [
        ({"aud": "someone-else"}, "bad_audience"),
        ({"iss": "rogue"}, "bad_issuer"),
        ({"exp": int(time.time()) - 60}, "expired"),
    ],
)
def test_verify_rejects_claim_violations(override, code):
    priv, v = _verifier()
    with pytest.raises(GrantVerificationError) as e:
        v.verify(_token(priv, **override))
    assert e.value.code == code


def test_verify_rejects_wrong_signature():
    _, jwks = _keypair()
    other_priv = Ed25519PrivateKey.generate()
    v = GrantVerifier(jwks=jwks)
    with pytest.raises(GrantVerificationError) as e:
        v.verify(_token(other_priv))  # same kid, different key
    assert e.value.code == "bad_signature"


def test_verify_rejects_unsupported_alg_and_malformed():
    _, v = _verifier()
    hs = pyjwt.encode(
        {"sub": "u", "aud": authz.AUD_DEFAULT, "iss": authz.ISS_DEFAULT,
         "exp": int(time.time()) + 60},
        "secret-secret-secret-secret-32bytes!!", algorithm="HS256", headers={"kid": KID},
    )
    with pytest.raises(GrantVerificationError) as e:
        v.verify(hs)
    assert e.value.code == "unsupported_alg"
    with pytest.raises(GrantVerificationError) as e:
        v.verify("not-a-jwt")
    assert e.value.code == "malformed_token"


def test_verify_required_scope():
    priv, v = _verifier()
    with pytest.raises(GrantVerificationError) as e:
        v.verify(_token(priv), required_scope="data:admin")
    assert e.value.code == "scope_denied"


def test_verify_unknown_kid_refreshes_jwks_once_then_denies():
    priv, jwks = _keypair()
    calls = []

    def http_get(url):
        calls.append(url)
        return jwks

    v = GrantVerifier("http://jwks.test/jwks.json", http_get=http_get)
    with pytest.raises(GrantVerificationError) as e:
        v.verify(_token(priv, kid="rotated:9"))
    assert e.value.code == "unknown_kid"
    assert calls == ["http://jwks.test/jwks.json"]  # forced exactly one refresh


def test_verify_rotated_kid_picked_up_by_refresh():
    priv, jwks = _keypair()
    new_priv, new_jwks = _keypair(kid="fd-open-data-mcp:2")
    calls = []

    def http_get(url):
        calls.append(url)
        return new_jwks

    v = GrantVerifier("http://jwks.test/jwks.json", jwks=jwks, http_get=http_get)
    g = v.verify(_token(new_priv, kid="fd-open-data-mcp:2"))
    assert g.sub == "user:alice"
    assert calls == ["http://jwks.test/jwks.json"]


def test_verify_jwks_unavailable_with_no_cached_keys():
    priv, _ = _keypair()
    v = GrantVerifier("http://jwks.test/jwks.json", http_get=lambda url: 1 / 0)
    with pytest.raises(GrantVerificationError) as e:
        v.verify(_token(priv))
    assert e.value.code == "jwks_unavailable"


def test_verify_stale_jwks_failure_keeps_cached_keys():
    priv, jwks = _keypair()
    clock = [100.0]

    def http_get(url):
        raise OSError("jwks endpoint down")

    v = GrantVerifier("http://jwks.test/jwks.json", jwks=jwks, ttl=10.0,
                      http_get=http_get, now=lambda: clock[0])
    clock[0] = 1000.0  # cache stale -> tries to refresh -> fails -> falls back to cached key
    g = v.verify(_token(priv))
    assert g.sub == "user:alice"


def test_verifier_from_env(monkeypatch):
    assert authz.verifier_from_env() is None
    monkeypatch.setenv(authz.ENV_JWKS_URL, "http://jwks.test/jwks.json")
    v1 = authz.verifier_from_env()
    v2 = authz.verifier_from_env()
    assert isinstance(v1, GrantVerifier) and v1 is v2
    monkeypatch.setenv(authz.ENV_AUD, "other-aud")
    v3 = authz.verifier_from_env()
    assert v3 is not v1 and v3.aud == "other-aud"


# ── ASGI gate: server.GrantAuthMiddleware ───────────────────────────────────


def _run_asgi(app, *, path="/mcp", headers=None, client=("127.0.0.1", 50000)):
    scope = {
        "type": "http",
        "method": "POST",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
        "client": client,
        "server": ("127.0.0.1", 8000),
        "scheme": "http",
        "http_version": "1.1",
    }
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    asyncio.run(app(scope, receive, send))
    status = sent[0]["status"]
    body = json.loads(sent[-1]["body"].decode() or "{}")
    return status, body


class _Echo:
    async def __call__(self, scope, receive, send):
        grant = ((scope.get("state") or {}).get("fd_auth") or {}).get("grant")
        body = {
            "sub": grant.sub if grant else None,
            "mode": grant.mode if grant else None,
            "scopes": sorted(grant.scopes) if grant else [],
        }
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": json.dumps(body).encode()})


def _gate():
    from fd_open_data_mcp.server import GrantAuthMiddleware

    return GrantAuthMiddleware(_Echo())


def test_gate_unconfigured_admits_loopback_only():
    gate = _gate()
    status, body = _run_asgi(gate)
    assert status == 200 and body["sub"] == "principal:local" and body["mode"] == "local"
    status, body = _run_asgi(gate, client=("203.0.113.5", 5000))
    assert status == 401 and body["code"] == "auth_not_configured"


def test_gate_legacy_bearer(monkeypatch):
    monkeypatch.setenv("MCP_BEARER_TOKEN", "s3cret")
    gate = _gate()
    status, body = _run_asgi(gate, client=("203.0.113.5", 5000))
    assert status == 401 and body["code"] == "missing_token"
    status, body = _run_asgi(gate, headers={"Authorization": "Bearer nope"},
                             client=("203.0.113.5", 5000))
    assert status == 401 and body["code"] == "invalid_token"
    status, body = _run_asgi(gate, headers={"Authorization": "Bearer s3cret"},
                             client=("203.0.113.5", 5000))
    assert status == 200 and body["mode"] == "legacy" and body["sub"] == "service:legacy-bearer"


def _install_env_verifier(monkeypatch, verifier):
    url = "http://jwks.test/jwks.json"
    monkeypatch.setenv(authz.ENV_JWKS_URL, url)
    authz._VERIFIER_CACHE[(url, authz.AUD_DEFAULT, authz.ISS_DEFAULT)] = verifier


def test_gate_verified_grant(monkeypatch):
    priv, v = _verifier()
    _install_env_verifier(monkeypatch, v)
    gate = _gate()
    token = _token(priv)
    status, body = _run_asgi(gate, headers={"Authorization": f"Bearer {token}",
                                            "X-Forwarded-For": "203.0.113.5"},
                             client=("203.0.113.5", 5000))
    assert status == 200 and body["sub"] == "user:alice" and body["mode"] == "grant"
    assert body["scopes"] == ["data:read"]

    status, body = _run_asgi(gate, headers={"Authorization": f"Bearer {_token(priv, aud='x')}"})
    assert status == 401 and body["code"] == "bad_audience"
    status, body = _run_asgi(gate, headers={"Authorization": "Bearer garbage"})
    assert status == 401 and body["code"] == "malformed_token"


def test_gate_missing_token_when_grant_configured(monkeypatch):
    _, v = _verifier()
    _install_env_verifier(monkeypatch, v)
    status, body = _run_asgi(_gate())
    assert status == 401 and body["code"] == "missing_token"


def test_gate_jwks_unavailable_is_503(monkeypatch):
    priv, _ = _keypair()
    v = GrantVerifier("http://jwks.test/jwks.json", http_get=lambda url: 1 / 0)
    _install_env_verifier(monkeypatch, v)
    status, body = _run_asgi(_gate(), headers={"Authorization": f"Bearer {_token(priv)}"})
    assert status == 503 and body["code"] == "jwks_unavailable"


def test_gate_exempt_path_bypasses_even_with_auth_configured(monkeypatch):
    monkeypatch.setenv("MCP_BEARER_TOKEN", "s3cret")
    status, body = _run_asgi(_gate(), path=wellknown.WELL_KNOWN_PATH)
    assert status == 200 and body["sub"] is None


def test_gate_passes_non_http_scope():
    from fd_open_data_mcp.server import GrantAuthMiddleware

    seen = {}

    async def app(scope, receive, send):
        seen["type"] = scope["type"]

    asyncio.run(GrantAuthMiddleware(app)({"type": "lifespan"}, None, None))
    assert seen["type"] == "lifespan"


# ── FastMCP AuthzMiddleware ────────────────────────────────────────────────


def _ctx(tool: str):
    return types.SimpleNamespace(message=types.SimpleNamespace(name=tool))


def test_authz_middleware_filters_list_tools_by_grant(monkeypatch):
    read_tools, admin_tools = _tables()
    sample = [types.SimpleNamespace(name=read_tools[0]),
              types.SimpleNamespace(name=admin_tools[0])]
    grant = Grant(sub="user:alice", scopes=frozenset({"data:read"}))
    monkeypatch.setattr(authz, "current_request_grant", lambda: grant)

    async def call_next(context):
        return sample

    mw = authz.AuthzMiddleware()
    listed = asyncio.run(mw.on_list_tools(None, call_next))
    assert [t.name for t in listed] == [read_tools[0]]


def test_authz_middleware_denies_and_records_ledger(monkeypatch, tmp_path):
    from fastmcp.exceptions import ToolError

    _, admin_tools = _tables()
    ledger = tmp_path / "calls.jsonl"
    monkeypatch.setenv(authz.ENV_LEDGER, str(ledger))
    grant = Grant(sub="user:alice", scopes=frozenset({"data:read"}), actor="agent:planner")
    monkeypatch.setattr(authz, "current_request_grant", lambda: grant)

    async def call_next(context):
        raise AssertionError("must not be called when denied")

    mw = authz.AuthzMiddleware()
    with pytest.raises(ToolError) as e:
        asyncio.run(mw.on_call_tool(_ctx(admin_tools[0]), call_next))
    assert "permission_denied: scope_denied" in str(e.value)

    event = json.loads(ledger.read_text().strip())
    assert event["tool"] == admin_tools[0]
    assert event["outcome"] == "denied" and event["code"] == "scope_denied"
    assert event["principal"] == "user:alice" and event["actor"] == "agent:planner"
    assert event["scope"] == "data:admin" and event["mode"] == "grant"


def test_authz_middleware_allows_and_records_ok(monkeypatch, tmp_path):
    read_tools, _ = _tables()
    ledger = tmp_path / "calls.jsonl"
    monkeypatch.setenv(authz.ENV_LEDGER, str(ledger))
    grant = Grant(sub="user:alice", scopes=frozenset({"data:read"}))
    monkeypatch.setattr(authz, "current_request_grant", lambda: grant)

    async def call_next(context):
        return {"content": "fine"}

    mw = authz.AuthzMiddleware()
    out = asyncio.run(mw.on_call_tool(_ctx(read_tools[0]), call_next))
    assert out == {"content": "fine"}
    event = json.loads(ledger.read_text().strip())
    assert event["outcome"] == "ok" and event["code"] == "ok"
    assert event["tool"] == read_tools[0] and event["duration_ms"] is not None


def test_authz_middleware_records_error_and_reraises(monkeypatch, tmp_path):
    read_tools, _ = _tables()
    ledger = tmp_path / "calls.jsonl"
    monkeypatch.setenv(authz.ENV_LEDGER, str(ledger))
    monkeypatch.setattr(authz, "current_request_grant", lambda: LOCAL_GRANT)

    async def call_next(context):
        raise RuntimeError("boom")

    mw = authz.AuthzMiddleware()
    with pytest.raises(RuntimeError):
        asyncio.run(mw.on_call_tool(_ctx(read_tools[0]), call_next))
    event = json.loads(ledger.read_text().strip())
    assert event["outcome"] == "error" and event["code"] == "tool_error"
    assert event["principal"] == "principal:local" and event["mode"] == "local"


def test_authz_middleware_denies_when_no_grant(monkeypatch):
    from fastmcp.exceptions import ToolError

    read_tools, _ = _tables()
    monkeypatch.setattr(authz, "current_request_grant", lambda: None)

    async def call_next(context):
        raise AssertionError("must not be called")

    with pytest.raises(ToolError) as e:
        asyncio.run(authz.AuthzMiddleware().on_call_tool(_ctx(read_tools[0]), call_next))
    assert "permission_denied: no_grant" in str(e.value)


# ── 真实 FastMCP 实例：中间件端到端（stdio/进程内 → LOCAL_GRANT） ─────────────


def _make_tool(name: str):
    """FastMCP.add_tool(tool) takes its name from fn.__name__ (fastmcp 4.2)."""

    async def _tool():
        """test tool"""
        return "ok"

    _tool.__name__ = name
    return _tool


def test_fastmcp_middleware_end_to_end_local_grant():
    from fastmcp import FastMCP
    from fastmcp.exceptions import ToolError

    read_tools, admin_tools = _tables()
    server = FastMCP("authz-e2e")
    local_name = read_tools[0]
    admin_name = admin_tools[0]
    undeclared_name = "undeclared_tool_xyz"

    for name in (local_name, admin_name, undeclared_name):
        server.add_tool(_make_tool(name))

    server.add_middleware(authz.AuthzMiddleware())

    async def main():
        listed = await server.list_tools()
        names = {t.name for t in listed}
        # LOCAL_GRANT holds data:admin -> declared tools listed; undeclared
        # tool (no scope in the table) is fail-closed, so not listed.
        assert {local_name, admin_name} <= names
        assert undeclared_name not in names
        await server.call_tool(local_name, {})
        await server.call_tool(admin_name, {})
        with pytest.raises(ToolError) as e:
            await server.call_tool(undeclared_name, {})
        assert "permission_denied: unknown_tool" in str(e.value)

    asyncio.run(main())


def test_fastmcp_middleware_end_to_end_scope_limited_grant(monkeypatch):
    from fastmcp import FastMCP
    from fastmcp.exceptions import ToolError

    read_tools, admin_tools = _tables()
    server = FastMCP("authz-e2e-2")
    for name in (read_tools[0], admin_tools[0]):
        server.add_tool(_make_tool(name))
    server.add_middleware(authz.AuthzMiddleware())

    grant = Grant(sub="user:bob", scopes=frozenset({"data:read"}), mode="grant")
    monkeypatch.setattr(authz, "current_request_grant", lambda: grant)

    async def main():
        listed = await server.list_tools()
        assert {t.name for t in listed} == {read_tools[0]}
        await server.call_tool(read_tools[0], {})
        with pytest.raises(ToolError) as e:
            await server.call_tool(admin_tools[0], {})
        assert "permission_denied: scope_denied" in str(e.value)

    asyncio.run(main())

# ── 真实 HTTP 栈端到端：GrantAuthMiddleware → request.state.fd_auth → AuthzMiddleware


def _http_server():
    """小 FastMCP 服务：三个工具（data:read / data:admin / 未在 scope 表里）。"""
    from fastmcp import FastMCP

    read_tools, admin_tools = _tables()
    server = FastMCP("authz-http-e2e")
    for name in (read_tools[0], admin_tools[0], "undeclared_tool_xyz"):
        server.add_tool(_make_tool(name))
    server.add_middleware(authz.AuthzMiddleware())
    return server, read_tools[0], admin_tools[0]


def test_http_stack_local_loopback_end_to_end():
    from fastmcp.utilities.tests import asgi_server
    from starlette.middleware import Middleware as StarletteMiddleware
    from fd_open_data_mcp.server import GrantAuthMiddleware

    server, read_name, admin_name = _http_server()

    async def main():
        async with asgi_server(
            server, middleware=[StarletteMiddleware(GrantAuthMiddleware)]
        ) as running:
            async with running.client() as client:  # no auth configured, loopback → LOCAL_GRANT
                names = {t.name for t in await client.list_tools()}
                assert {read_name, admin_name} <= names
                assert "undeclared_tool_xyz" not in names
                await client.call_tool(read_name, {})
                await client.call_tool(admin_name, {})
                with pytest.raises(Exception) as e:
                    await client.call_tool("undeclared_tool_xyz", {})
                assert "permission_denied" in str(e.value)

    asyncio.run(main())


def test_http_stack_legacy_bearer_end_to_end(monkeypatch):
    from fastmcp.utilities.tests import asgi_server
    from starlette.middleware import Middleware as StarletteMiddleware
    from fd_open_data_mcp.server import GrantAuthMiddleware

    monkeypatch.setenv("MCP_BEARER_TOKEN", "s3cret")
    server, read_name, _ = _http_server()

    async def main():
        async with asgi_server(
            server, middleware=[StarletteMiddleware(GrantAuthMiddleware)]
        ) as running:
            async with running.client(headers={"Authorization": "Bearer s3cret"}) as client:
                await client.call_tool(read_name, {})
            with pytest.raises(Exception):
                async with running.client() as client:
                    await client.list_tools()
            with pytest.raises(Exception):
                async with running.client(headers={"Authorization": "Bearer wrong"}) as client:
                    await client.list_tools()

    asyncio.run(main())


def test_http_stack_verified_grant_end_to_end(monkeypatch):
    from fastmcp.utilities.tests import asgi_server
    from starlette.middleware import Middleware as StarletteMiddleware
    from fd_open_data_mcp.server import GrantAuthMiddleware

    priv, v = _verifier()
    _install_env_verifier(monkeypatch, v)
    server, read_name, admin_name = _http_server()
    token = _token(priv, scope=["data:read"])

    async def main():
        async with asgi_server(
            server, middleware=[StarletteMiddleware(GrantAuthMiddleware)]
        ) as running:
            async with running.client(headers={"Authorization": f"Bearer {token}"}) as client:
                names = {t.name for t in await client.list_tools()}
                assert read_name in names and admin_name not in names
                await client.call_tool(read_name, {})
                with pytest.raises(Exception) as e:
                    await client.call_tool(admin_name, {})
                assert "permission_denied: scope_denied" in str(e.value)
            with pytest.raises(Exception):
                async with running.client(headers={"Authorization": f"Bearer {_token(priv, aud='x')}"}) as client:
                    await client.list_tools()

    asyncio.run(main())
