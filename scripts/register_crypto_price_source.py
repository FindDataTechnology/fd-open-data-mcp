"""Register the crypto price datasource and seed its per-source identifiers.

Change `multi-asset-trading` (data layer). `register_datasource` installs the
function/columns/concepts/entities; it does not seed
``entity_source_identifiers`` because those are source-specific addresses
(yfinance wants ``BTC-USD`` while the canonical entity code is ``BTC``).

Run against the environment whose ``FD_OPEN_DATA_MCP_DATABASE_URL`` points at
the ontology store:

    FD_OPEN_DATA_MCP_DATABASE_URL=... python scripts/register_crypto_price_source.py --dry-run
    FD_OPEN_DATA_MCP_DATABASE_URL=... python scripts/register_crypto_price_source.py

Idempotent: the manifest upserts and identifiers upsert on
(entity_type, entity_id, source).
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

MANIFEST = REPO / "fd_open_data_mcp" / "datasources" / "yfinance_crypto.yaml"

#: canonical crypto code -> per-source identifier (Yahoo symbol)
IDENTIFIERS = {"BTC": "BTC-USD", "ETH": "ETH-USD"}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    from fd_open_data_protocol.loader import load_catalog

    from fd_open_data_mcp.catalog.register import register_datasource
    from fd_open_data_mcp.db import get_database
    from fd_open_data_mcp.entities.resolver import add_identifier
    from fd_open_data_mcp.models import Entity

    manifest = load_catalog(str(MANIFEST))
    session = get_database().get_session()
    try:
        summary = register_datasource(manifest, session)
        seeded = 0
        for code, symbol in IDENTIFIERS.items():
            entity = (
                session.query(Entity)
                .filter_by(entity_type="crypto", code=code)
                .first()
            )
            if entity is None:
                print(f"  ! crypto entity {code} missing; identifier not seeded")
                continue
            add_identifier(session, "crypto", entity.id, "yfinance", symbol)
            seeded += 1
        if args.dry_run:
            session.rollback()
            print(f"dry-run: would register {summary} and seed {seeded} identifiers")
        else:
            session.commit()
            print(f"registered {summary}; seeded {seeded} identifiers")
        return 0
    finally:
        session.close()


if __name__ == "__main__":
    raise SystemExit(main())
