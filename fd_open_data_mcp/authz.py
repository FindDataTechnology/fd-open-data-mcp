"""AI-native 授权层：delegation grant → scope → 工具（ai-native-substrate W1）。

数据面 MCP 的统一裁决点。平台网关签发 Ed25519 短时委托令牌（`docs/delegation-grant.md`），
本服务**离线**用 JWKS 验签（`registry.auth.grant_verify` 的下游形状），把 claims
（主体 `sub` / 代理 `act` / 租户 `tenant` / `run` / `scope[]`）变成 `Grant`；再由
`decide(grant, tool)` 按随包 `tool-scopes.json` 裁决「这个工具所需的 scope，调用方有没有」。

三条纪律（与 agent-rbac 蓝图同形）：

1. **deny 优先**：没有 grant、grant 无效、scope 不足 → 拒；
2. **未知 fail-closed**：不在 `tool-scopes.json` 里的工具、不在词表里的 scope → 拒；
3. **只列出调得动的**：`on_list_tools` 用同一份裁决裁剪工具列表，不展示「看得到但调不动」的工具。

三条入口模式（`Grant.mode`）：

- `grant`  —— HTTP + `FD_OPEN_DATA_GRANT_JWKS_URL`：Bearer 是委托令牌，离线验签；
- `legacy` —— HTTP + `MCP_BEARER_TOKEN`：历史共享 bearer，映射为服务主体、全 scope（兼容期，
  账本里记为 `legacy`，不算匿名）；
- `local`  —— stdio / 回环 HTTP 且**未配置任何鉴权**：本机主体 `principal:local`，全 scope。
  非回环 HTTP 且未配置鉴权 → **不发 grant**（401），这是对旧「未设 token = 不拦」的修正。
"""
from __future__ import annotations

import base64
import hmac
import json
import logging
import os
import threading
import time
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Iterable

from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext

logger = logging.getLogger(__name__)

# ── env / 常量 ──────────────────────────────────────────────────────────────

ENV_JWKS_URL = "FD_OPEN_DATA_GRANT_JWKS_URL"
ENV_AUD = "FD_OPEN_DATA_GRANT_AUD"
ENV_ISS = "FD_OPEN_DATA_GRANT_ISSUER"
ENV_LEDGER = "FD_OPEN_DATA_CALL_LEDGER"
ENV_LEGACY_TOKEN = "MCP_BEARER_TOKEN"

AUD_DEFAULT = "fd-open-data-mcp"
ISS_DEFAULT = "mcp-gateway"

SCOPES_PATH = Path(__file__).resolve().parent / "tool-scopes.json"


@lru_cache(maxsize=1)
def _scope_table() -> dict[str, Any]:
    doc = json.loads(SCOPES_PATH.read_text(encoding="utf-8"))
    if doc.get("schema") != "mcp-tool-scopes/v1":
        raise RuntimeError(f"tool-scopes.json schema mismatch: {doc.get('schema')!r}")
    return doc


def scope_vocabulary() -> dict[str, str]:
    """scope → 人类可读说明。"""
    return dict(_scope_table()["scopes"])


@lru_cache(maxsize=1)
def tool_scopes() -> dict[str, str]:
    """工具名 → 所需 scope（随包 tool-scopes.json，测试钉住它与 manifest 一致）。"""
    return dict(_scope_table()["tools"])


def all_scopes() -> frozenset[str]:
    return frozenset(scope_vocabulary())


def scope_for_tool(tool: str) -> str | None:
    return tool_scopes().get(tool)


# ── grant 与裁决 ─────────────────────────────────────────────────────────────


class GrantVerificationError(Exception):
    """A bearer could not be turned into a Grant. `.code` is machine-readable."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Grant:
    """What the caller is allowed to do, reduced from either a JWT or a local mode."""

    sub: str
    scopes: frozenset[str]
    tenant: str | None = None
    run: str | None = None
    actor: str | None = None
    jti: str | None = None
    exp: int | None = None
    mode: str = "grant"  # grant | legacy | local

    @classmethod
    def from_claims(cls, claims: dict[str, Any], *, mode: str = "grant") -> "Grant":
        sub = claims.get("sub")
        if not isinstance(sub, str) or not sub.strip():
            raise GrantVerificationError("malformed_claims", "sub is required")
        raw_scope = claims.get("scope", [])
        if isinstance(raw_scope, str):
            raw_scope = raw_scope.split()
        if not isinstance(raw_scope, list) or not all(isinstance(s, str) for s in raw_scope):
            raise GrantVerificationError("malformed_claims", "scope must be a list of strings")
        act = claims.get("act")
        actor = act.get("sub") if isinstance(act, dict) else (act if isinstance(act, str) else None)
        tenant = claims.get("tenant")
        run = claims.get("run")
        jti = claims.get("jti")
        exp = claims.get("exp")
        return cls(
            sub=sub,
            scopes=frozenset(raw_scope),
            tenant=tenant if isinstance(tenant, str) else None,
            run=run if isinstance(run, str) else None,
            actor=actor if isinstance(actor, str) else None,
            jti=jti if isinstance(jti, str) else None,
            exp=int(exp) if isinstance(exp, (int, float)) else None,
            mode=mode,
        )


@dataclass(frozen=True)
class Decision:
    allowed: bool
    code: str
    reason: str = ""
    required_scope: str | None = None


def decide(grant: Grant | None, tool: str) -> Decision:
    """Pure decision: the one place that answers「这个调用方能不能调这个工具」.

    Order matters (deny-first, fail-closed):

    1. tool not in the scope table → deny `unknown_tool` (never infer a scope);
    2. no grant → deny `no_grant`;
    3. required scope not in the vocabulary → deny `unknown_scope`;
    4. required scope not held → deny `scope_denied`;
    5. otherwise allow.
    """
    required = scope_for_tool(tool)
    if required is None:
        return Decision(False, "unknown_tool", f"tool {tool!r} has no declared scope")
    if grant is None:
        return Decision(False, "no_grant", "no verified grant for this request", required)
    if required not in scope_vocabulary():
        return Decision(False, "unknown_scope", f"scope {required!r} is not in the vocabulary", required)
    if required not in grant.scopes:
        return Decision(
            False,
            "scope_denied",
            f"requires scope {required!r}; grant holds {sorted(grant.scopes)}",
            required,
        )
    return Decision(True, "ok", "", required)


LOCAL_GRANT = Grant(sub="principal:local", scopes=all_scopes(), mode="local")
LEGACY_GRANT = Grant(sub="service:legacy-bearer", scopes=all_scopes(), mode="legacy")


# ── 离线验签（Ed25519 + JWKS）────────────────────────────────────────────────


def _b64url_decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _jwks_to_keys(jwks: dict[str, Any]) -> dict[str, Any]:
    """JWK Set → {kid: Ed25519PublicKey}. 只认 Ed25519（OKP/EdDSA），其它一律跳过。"""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    keys: dict[str, Any] = {}
    for jwk in jwks.get("keys", []) or []:
        if not isinstance(jwk, dict):
            continue
        if jwk.get("kty") != "OKP" or jwk.get("crv") != "Ed25519":
            continue
        kid, x = jwk.get("kid"), jwk.get("x")
        if not isinstance(kid, str) or not isinstance(x, str):
            continue
        keys[kid] = Ed25519PublicKey.from_public_bytes(_b64url_decode(x))
    return keys


def _http_get_json(url: str, timeout: float = 5.0) -> dict[str, Any]:
    req = urllib.request.Request(url, headers={"accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - configured URL
        return json.loads(resp.read().decode("utf-8"))


class GrantVerifier:
    """Verify a delegation grant offline against a JWKS, pinning aud & iss.

    `jwks` 可以直接传（测试 / 内嵌），否则按 `jwks_url` 取并缓存 `ttl` 秒；
    遇到未见过的 `kid` 会强制刷新一次（密钥轮转），仍无则 `unknown_kid`。
    """

    def __init__(
        self,
        jwks_url: str | None = None,
        *,
        aud: str = AUD_DEFAULT,
        issuer: str = ISS_DEFAULT,
        jwks: dict[str, Any] | None = None,
        ttl: float = 300.0,
        http_get: Callable[[str], dict[str, Any]] | None = None,
        now: Callable[[], float] | None = None,
    ) -> None:
        self.jwks_url = jwks_url
        self.aud = aud
        self.issuer = issuer
        self.ttl = ttl
        self._http_get = http_get or _http_get_json
        self._now = now or time.monotonic
        self._keys: dict[str, Any] = {}
        self._fetched_at: float | None = None
        if jwks is not None:
            self._keys = _jwks_to_keys(jwks)
            self._fetched_at = self._now()

    # -- key cache ---------------------------------------------------------
    def _refresh(self) -> None:
        if not self.jwks_url:
            raise GrantVerificationError("jwks_unavailable", "no JWKS configured")
        try:
            doc = self._http_get(self.jwks_url)
        except Exception as exc:  # noqa: BLE001 - network is untrusted
            raise GrantVerificationError("jwks_unavailable", str(exc)) from exc
        if not isinstance(doc, dict) or not isinstance(doc.get("keys"), list):
            raise GrantVerificationError("jwks_unavailable", "JWKS payload has no keys[]")
        self._keys = _jwks_to_keys(doc)
        self._fetched_at = self._now()

    def _key(self, kid: str | None) -> Any:
        if not isinstance(kid, str) or not kid:
            raise GrantVerificationError("unknown_kid", "token header has no kid")
        stale = (
            self._fetched_at is None
            or (self._now() - self._fetched_at) > self.ttl
        )
        if kid not in self._keys:
            self._refresh()
            if kid not in self._keys:
                raise GrantVerificationError("unknown_kid", f"kid {kid!r} not in JWKS")
        elif stale:
            try:
                self._refresh()
            except GrantVerificationError:
                # A dead JWKS endpoint must not invalidate keys we already hold
                # within a still-valid token's lifetime (revocation is bounded by exp).
                logger.warning("JWKS refresh failed; using cached keys", exc_info=True)
        return self._keys.get(kid)

    # -- verify ------------------------------------------------------------
    def verify(self, token: str, *, required_scope: str | None = None) -> Grant:
        import jwt as pyjwt

        try:
            header = pyjwt.get_unverified_header(token)
        except pyjwt.InvalidTokenError as exc:
            raise GrantVerificationError("malformed_token", str(exc)) from exc
        if header.get("alg") != "EdDSA":
            raise GrantVerificationError("unsupported_alg", f"alg={header.get('alg')!r}")
        key = self._key(header.get("kid"))
        try:
            claims = pyjwt.decode(
                token,
                key=key,
                algorithms=["EdDSA"],
                audience=self.aud,
                issuer=self.issuer,
                options={"require": ["exp", "sub", "aud"]},
            )
        except pyjwt.ExpiredSignatureError as exc:
            raise GrantVerificationError("expired", str(exc)) from exc
        except pyjwt.InvalidAudienceError as exc:
            raise GrantVerificationError("bad_audience", str(exc)) from exc
        except pyjwt.InvalidIssuerError as exc:
            raise GrantVerificationError("bad_issuer", str(exc)) from exc
        except pyjwt.InvalidSignatureError as exc:
            raise GrantVerificationError("bad_signature", str(exc)) from exc
        except pyjwt.InvalidTokenError as exc:
            raise GrantVerificationError("invalid_token", str(exc)) from exc
        grant = Grant.from_claims(claims)
        if required_scope and required_scope not in grant.scopes:
            raise GrantVerificationError(
                "scope_denied", f"requires scope {required_scope!r}"
            )
        return grant


_VERIFIER_CACHE: dict[tuple[str, str, str], GrantVerifier] = {}
_VERIFIER_LOCK = threading.Lock()


def verifier_from_env() -> GrantVerifier | None:
    """The process verifier; None when FD_OPEN_DATA_GRANT_JWKS_URL is unset."""
    url = os.environ.get(ENV_JWKS_URL, "").strip()
    if not url:
        return None
    aud = os.environ.get(ENV_AUD, "").strip() or AUD_DEFAULT
    iss = os.environ.get(ENV_ISS, "").strip() or ISS_DEFAULT
    key = (url, aud, iss)
    with _VERIFIER_LOCK:
        verifier = _VERIFIER_CACHE.get(key)
        if verifier is None:
            verifier = GrantVerifier(url, aud=aud, issuer=iss)
            _VERIFIER_CACHE[key] = verifier
        return verifier


# ── 调用账本（JSONL 一行一调用）──────────────────────────────────────────────


_LEDGER_LOCK = threading.Lock()


def ledger_path() -> str:
    return os.environ.get(ENV_LEDGER, "").strip()


def emit_call_event(
    *,
    tool: str,
    outcome: str,
    code: str = "ok",
    grant: Grant | None = None,
    required_scope: str | None = None,
    duration_ms: float | None = None,
) -> None:
    """Append one ledger line when FD_OPEN_DATA_CALL_LEDGER is set.

    Shaped after the platform's unified call ledger (principal/actor/tenant/run/tool/
    outcome), plus the local additions we actually know (mode, scope, duration).
    A ledger write failure is logged and swallowed: bookkeeping must never fail a call.
    """
    path = ledger_path()
    if not path:
        return
    event = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "tool": tool,
        "outcome": outcome,
        "code": code,
        "mode": grant.mode if grant else "none",
        "principal": grant.sub if grant else None,
        "actor": grant.actor if grant else None,
        "tenant": grant.tenant if grant else None,
        "run": grant.run if grant else None,
        "grant_jti": grant.jti if grant else None,
        "scope": required_scope,
        "duration_ms": round(duration_ms, 3) if duration_ms is not None else None,
    }
    line = json.dumps(event, ensure_ascii=False) + "\n"
    try:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        with _LEDGER_LOCK:
            with p.open("a", encoding="utf-8") as fh:
                fh.write(line)
    except Exception:  # noqa: BLE001 - never fail the call for bookkeeping
        logger.warning("call ledger write failed (path=%s)", path, exc_info=True)


# ── FastMCP middleware：每个调用 / 每次列工具都过同一个裁决 ───────────────────


def current_request_grant() -> Grant | None:
    """The Grant for this request.

    HTTP：由 ASGI 网关（`server.GrantAuthMiddleware`）把验签结果写进
    ``request.state.fd_auth``；读不到就返回 None（fail-closed，不回落 local）。
    stdio / 进程内：没有 HTTP 请求 → 本机主体 `LOCAL_GRANT`。
    """
    try:
        from fastmcp.server.dependencies import get_http_request

        request = get_http_request()
    except Exception:  # noqa: BLE001 - no HTTP request in this task (stdio / in-process)
        return LOCAL_GRANT
    info = getattr(getattr(request, "state", None), "fd_auth", None)
    if isinstance(info, dict):
        grant = info.get("grant")
        if isinstance(grant, Grant):
            return grant
    return None


def _tool_name_from_context(context: Any) -> str:
    message = getattr(context, "message", None)
    name = getattr(message, "name", None)
    return name if isinstance(name, str) else ""


class AuthzMiddleware(Middleware):
    """FastMCP middleware: one decision point for tool calls and tool listing."""

    async def on_list_tools(self, context: MiddlewareContext, call_next: CallNext) -> Iterable[Any]:
        tools = await call_next(context)
        grant = current_request_grant()
        return [t for t in tools if decide(grant, getattr(t, "name", "")).allowed]

    async def on_call_tool(self, context: MiddlewareContext, call_next: CallNext) -> Any:
        from fastmcp.exceptions import ToolError

        tool = _tool_name_from_context(context)
        grant = current_request_grant()
        decision = decide(grant, tool)
        from fd_open_data_mcp import metrics

        if not decision.allowed:
            emit_call_event(
                tool=tool,
                outcome="denied",
                code=decision.code,
                grant=grant,
                required_scope=decision.required_scope,
            )
            metrics.record_tool_call(tool, "denied")
            raise ToolError(f"permission_denied: {decision.code} ({decision.reason})")

        started = time.monotonic()
        try:
            result = await call_next(context)
        except Exception:
            elapsed = time.monotonic() - started
            emit_call_event(
                tool=tool,
                outcome="error",
                code="tool_error",
                grant=grant,
                required_scope=decision.required_scope,
                duration_ms=elapsed * 1000.0,
            )
            metrics.record_tool_call(tool, "error", duration_s=elapsed)
            raise
        elapsed = time.monotonic() - started
        emit_call_event(
            tool=tool,
            outcome="ok",
            code="ok",
            grant=grant,
            required_scope=decision.required_scope,
            duration_ms=elapsed * 1000.0,
        )
        metrics.record_tool_call(tool, "ok", duration_s=elapsed)
        return result
