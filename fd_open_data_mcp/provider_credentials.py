"""Caller-bound provider keys (BYOK) — storage and the single injection point.

Change ``unify-data-provider-plane`` (provider-credential-binding). One row per
``(caller_key, provider_name)``; the value is an AES-256-GCM envelope whose AAD
binds the ciphertext to that pair, so a copied row fails to decrypt. Encryption
key comes from ``FD_PROVIDER_CREDENTIAL_KEY``; when it is unset this module
fails closed — it never stores or returns plaintext.

``run_upstream`` is the only reader (D3): it resolves the caller's key and makes
it available to the provider through :func:`bound_secret`, a context-local
value. Providers never read the env or the table themselves. ``credential=hub``
keeps the pre-change env behavior and never consults this module.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterator, Optional

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlalchemy.orm import Session

from fd_open_data_mcp.models import ProviderCredential

KEY_ENV = "FD_PROVIDER_CREDENTIAL_KEY"
_ENVELOPE_VERSION = 1
_ALGORITHM = "AES-256-GCM"
_HKDF_INFO = b"fd-provider-credential-v1"


class ProviderCredentialError(RuntimeError):
    """Base error for the BYOK store."""


class ProviderCredentialUnavailable(ProviderCredentialError):
    """The server-side encryption key is not configured — fail closed."""


class NeedsKeyBinding(ProviderCredentialError):
    """The caller requested a ``credential=user`` provider without a key.

    Explicit by design: never fall back to a shared/default key, because that
    would silently spend the platform's quota under the caller's request.
    """

    code = "needs_key_binding"

    def __init__(self, caller_key: str, provider_name: str) -> None:
        self.caller_key = caller_key
        self.provider_name = provider_name
        super().__init__(
            f"needs_key_binding: caller {caller_key!r} has no key bound for "
            f"provider {provider_name!r}; bind one before fetching"
        )

    def to_dict(self) -> dict:
        return {"error": self.code, "provider": self.provider_name,
                "detail": str(self)}


_bound_secret: ContextVar[Optional[str]] = ContextVar("fd_bound_provider_secret", default=None)


def bound_secret() -> Optional[str]:
    """The caller-bound key for the upstream call currently being made."""
    return _bound_secret.get()


@contextmanager
def use_bound_secret(secret: Optional[str]) -> Iterator[None]:
    token = _bound_secret.set(secret)
    try:
        yield
    finally:
        _bound_secret.reset(token)


def _cipher() -> AESGCM:
    raw = (os.environ.get(KEY_ENV) or "").strip()
    if not raw:
        raise ProviderCredentialUnavailable(
            f"{KEY_ENV} is not configured; refusing to handle provider keys"
        )
    derived = HKDF(algorithm=hashes.SHA256(), length=32, salt=None,
                   info=_HKDF_INFO).derive(raw.encode("utf-8"))
    return AESGCM(derived)


def _aad(caller_key: str, provider_name: str) -> bytes:
    return f"{_ALGORITHM}|{caller_key}|{provider_name}".encode("utf-8")


def _encrypt(caller_key: str, provider_name: str, secret: str) -> str:
    nonce = os.urandom(12)
    ct = _cipher().encrypt(nonce, secret.encode("utf-8"), _aad(caller_key, provider_name))
    return json.dumps({
        "version": _ENVELOPE_VERSION,
        "algorithm": _ALGORITHM,
        "nonce": base64.b64encode(nonce).decode("ascii"),
        "ciphertext": base64.b64encode(ct).decode("ascii"),
    }, separators=(",", ":"))


def _decrypt(caller_key: str, provider_name: str, envelope: str) -> str:
    try:
        doc = json.loads(envelope)
        if doc.get("version") != _ENVELOPE_VERSION or doc.get("algorithm") != _ALGORITHM:
            raise ValueError("unknown envelope version/algorithm")
        nonce = base64.b64decode(doc["nonce"])
        ct = base64.b64decode(doc["ciphertext"])
    except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise ProviderCredentialError(
            f"provider credential for {provider_name!r} is not a valid envelope"
        ) from exc
    try:
        return _cipher().decrypt(nonce, ct, _aad(caller_key, provider_name)).decode("utf-8")
    except ProviderCredentialUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001 - bad tag / wrong key -> explicit denial
        raise ProviderCredentialError(
            f"provider credential for {provider_name!r} failed authentication"
        ) from exc


def bind_provider_key(session: Session, caller_key: str, provider_name: str,
                      secret: str) -> dict:
    """Create or replace one caller's key for one provider. Ciphertext only."""
    caller_key = (caller_key or "").strip()
    provider_name = (provider_name or "").strip()
    if not caller_key:
        raise ValueError("caller_key is required")
    if not provider_name:
        raise ValueError("provider_name is required")
    if not secret or not secret.strip():
        raise ValueError("secret is required")
    envelope = _encrypt(caller_key, provider_name, secret)
    row = (session.query(ProviderCredential)
           .filter_by(caller_key=caller_key, provider_name=provider_name).first())
    if row is None:
        row = ProviderCredential(caller_key=caller_key, provider_name=provider_name,
                                 ciphertext=envelope)
        session.add(row)
    else:
        row.ciphertext = envelope
    session.commit()
    return {"caller_key": caller_key, "provider": provider_name, "bound": True}


def unbind_provider_key(session: Session, caller_key: str, provider_name: str) -> dict:
    row = (session.query(ProviderCredential)
           .filter_by(caller_key=caller_key, provider_name=provider_name).first())
    if row is None:
        raise ValueError(f"no key bound for caller {caller_key!r} provider {provider_name!r}")
    session.delete(row)
    session.commit()
    return {"caller_key": caller_key, "provider": provider_name, "unbound": True}


def has_provider_key(session: Session, caller_key: str, provider_name: str) -> bool:
    return (session.query(ProviderCredential)
            .filter_by(caller_key=caller_key, provider_name=provider_name).first()) is not None


def get_provider_key(session: Session, caller_key: str, provider_name: str) -> Optional[str]:
    """The caller's decrypted key, or None when unbound. Only for the chokepoint."""
    row = (session.query(ProviderCredential)
           .filter_by(caller_key=caller_key, provider_name=provider_name).first())
    if row is None:
        return None
    return _decrypt(caller_key, provider_name, row.ciphertext)


def list_provider_keys(session: Session, caller_key: str) -> list[dict]:
    """Providers this caller has bound — never the secret material."""
    rows = (session.query(ProviderCredential)
            .filter_by(caller_key=caller_key).order_by(ProviderCredential.provider_name).all())
    return [{"provider": r.provider_name, "bound": True,
             "fingerprint": hashlib.sha256(r.ciphertext.encode()).hexdigest()[:12]}
            for r in rows]
