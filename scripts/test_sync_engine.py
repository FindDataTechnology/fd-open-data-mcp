"""
Test script for entity sync engine.
"""
import os

import pytest

from fd_open_data_mcp.sync.engine import EntitySyncEngine

# Legacy manual script: reads the old `entity_sources` config table, which is not
# part of the current schema baseline. Sync-engine coverage lives in
# tests/test_sqlite_compatibility.py.
@pytest.mark.skip(
    reason="legacy manual script depends on removed entity_sources table; "
           "sync engine is covered by tests/test_sqlite_compatibility.py"
)
def test_sync():
    """Test the sync engine with a single entity type."""
    print("Testing entity sync engine...")

    # Point at the local shared PostgreSQL (5432) unless a deployment DSN is supplied.
    # 30432 was the legacy SSH-tunnel port for the old remote database.
    database_url = os.environ.get(
        "FD_OPEN_DATA_MCP_DATABASE_URL",
        "postgresql://fd@127.0.0.1:5432/fd_open_data",
    )

    engine = EntitySyncEngine(database_url=database_url)

    # Test syncing 'country' type (should be fast, small dataset)
    print("\n[1] Testing country sync...")
    result = engine.sync_entity_type('country')

    print(f"\nSync result for 'country':")
    print(f"  Status: {result['status']}")
    print(f"  Inserted: {result['inserted_count']}")
    print(f"  Updated: {result['updated_count']}")
    print(f"  Errors: {result['error_count']}")
    print(f"  Duration: {result['duration_seconds']:.2f}s")

    if result.get('error_message'):
        print(f"\nError message: {result['error_message']}")

    # Test syncing 'stock' type (larger dataset)
    print("\n[2] Testing stock sync...")
    result = engine.sync_entity_type('stock')

    print(f"\nSync result for 'stock':")
    print(f"  Status: {result['status']}")
    print(f"  Inserted: {result['inserted_count']}")
    print(f"  Updated: {result['updated_count']}")
    print(f"  Errors: {result['error_count']}")
    print(f"  Duration: {result['duration_seconds']:.2f}s")

    if result.get('error_message'):
        print(f"\nError message: {result['error_message']}")

    print("\n" + "="*60)
    print("Sync engine test completed!")
    print("="*60)

if __name__ == "__main__":
    test_sync()
