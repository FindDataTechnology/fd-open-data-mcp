"""Edge pairing and long-key lifecycle (provider-credential-binding spec).

Pairing tokens are one-time: a redeemed token is marked used inside the same
transaction that creates the long key, so a replay finds it used. Long keys are
stored hashed; revocation is checked on every observation request (no cache), so
it takes effect on the next outbound call.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy.orm import Session

from fd_open_data_mcp.models import EdgeConnectorKey, EdgePairingToken, EdgeProviderState

PAIRING_PREFIX = "fwp_"
KEY_PREFIX = "fwk_"


class EdgeAuthError(RuntimeError):
    """Pairing token invalid/reused/expired, or connector key rejected."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _plain(prefix: str) -> str:
    return prefix + secrets.token_urlsafe(32)


def issue_pairing_token(session: Session, provider: str,
                        label: Optional[str] = None,
                        ttl_hours: int = 24) -> dict:
    """Mint a one-time token for ``provider``; only the caller sees the plaintext."""
    provider = (provider or "").strip()
    if not provider:
        raise ValueError("provider is required: a pairing token must name the one provider it authorizes")
    token = _plain(PAIRING_PREFIX)
    session.add(EdgePairingToken(
        token_hash=_hash(token), label=label, provider_name=provider,
        expires_at=_now() + timedelta(hours=ttl_hours),
    ))
    session.commit()
    return {"token": token, "expires_in_hours": ttl_hours}


def redeem_pairing_token(session: Session, token: str,
                         label: Optional[str] = None) -> dict:
    """Exchange a fresh token for a long key. Plaintext key is returned once."""
    token = (token or "").strip()
    row = (session.query(EdgePairingToken)
           .filter_by(token_hash=_hash(token)).first()) if token else None
    if row is None:
        raise EdgeAuthError("unknown pairing token")
    if row.used_at is not None:
        raise EdgeAuthError("pairing token already used")
    expires = row.expires_at
    if expires is not None:
        # SQLite strips tzinfo; treat a naive stored timestamp as UTC.
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        if expires < _now():
            raise EdgeAuthError("pairing token expired")
    key = _plain(KEY_PREFIX)
    # Atomic claim: two redeemers can both pass the SELECT above (TOCTOU), so
    # only a conditional UPDATE that still sees used_at IS NULL may mint a key.
    claimed = (session.query(EdgePairingToken)
               .filter(EdgePairingToken.id == row.id,
                       EdgePairingToken.used_at.is_(None))
               .update({EdgePairingToken.used_at: _now()},
                       synchronize_session=False))
    if claimed != 1:
        session.rollback()
        raise EdgeAuthError("pairing token already used")
    session.add(EdgeConnectorKey(key_hash=_hash(key), label=label or row.label,
                                 provider_name=row.provider_name))
    session.commit()
    return {"key": key, "key_id": None}


def verify_connector_key(session: Session, key: str) -> EdgeConnectorKey:
    """Return the live key row, or raise. Revocation is checked here every time."""
    key = (key or "").strip()
    row = (session.query(EdgeConnectorKey)
           .filter_by(key_hash=_hash(key)).first()) if key else None
    if row is None or row.revoked_at is not None:
        raise EdgeAuthError("connector key rejected")
    # Constant-time comparison is moot for a hash lookup, but keep the hash
    # comparison explicit so a future store change cannot regress to prefix match.
    if not hmac.compare_digest(row.key_hash, _hash(key)):
        raise EdgeAuthError("connector key rejected")
    return row


def revoke_connector_key(session: Session, key_id: int) -> dict:
    row = session.get(EdgeConnectorKey, key_id)
    if row is None:
        raise EdgeAuthError(f"unknown connector key {key_id}")
    row.revoked_at = _now()
    session.commit()
    return {"key_id": key_id, "revoked": True}


def mark_provider_state(session: Session, provider: str, outcome: str,
                        error: Optional[str] = None) -> None:
    """Record the runner's last delivery outcome for one provider."""
    row = (session.query(EdgeProviderState)
           .filter_by(provider_name=provider).first())
    if row is None:
        row = EdgeProviderState(provider_name=provider)
        session.add(row)
    row.last_outcome = outcome
    row.last_error = (error or "")[:2000] or None
    row.last_seen_at = _now()
    session.commit()
