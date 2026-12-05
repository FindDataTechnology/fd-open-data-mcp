"""Tests for migrate_stage's schema-gate-before-migration behavior."""
from __future__ import annotations

import logging
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

import pytest

from fd_open_data_mcp.db import GateVerdict
from fd_open_data_mcp.db.migrate_stage import run


def _chain(chain_rev: list[str]) -> MagicMock:
    revs = [MagicMock(revision=r) for r in chain_rev]
    sd = MagicMock()
    sd.walk_revisions.return_value = reversed(revs)
    return sd


def _conn(rev: list[str]) -> MagicMock:
    rows = [(r,) for r in rev]
    conn = MagicMock()
    conn.exec_driver_sql.return_value.fetchall.return_value = rows
    return conn


def _enter_all(verdict, gate_msg, chain_rev, db_rev):
    sd = _chain(chain_rev)
    conn = _conn(db_rev)
    engine = MagicMock()
    engine.connect.return_value.__enter__.return_value = conn
    stack = ExitStack()
    stack.enter_context(patch("fd_open_data_mcp.db.evaluate_schema_gate", return_value=(verdict, gate_msg)))
    mock_sd = MagicMock()
    mock_sd.from_config.return_value = sd
    stack.enter_context(patch("alembic.script.ScriptDirectory", mock_sd))
    stack.enter_context(patch("fd_open_data_mcp.db.migrate_stage._lock_engine", return_value=engine))
    mock_upgrade = MagicMock()
    stack.enter_context(patch("alembic.command.upgrade", mock_upgrade))
    return stack, mock_upgrade


def test_ahead_unknown_skips(monkeypatch):
    monkeypatch.setenv("FD_OPEN_DATA_MCP_DATABASE_URL", "postgresql://x")
    stack, upgrade = _enter_all(GateVerdict.AHEAD_UNKNOWN, "ahead", ["0018_a", "0034_head"], ["0035_new"])
    with stack:
        run()
    upgrade.assert_not_called()


def test_current_skips(monkeypatch, caplog):
    monkeypatch.setenv("FD_OPEN_DATA_MCP_DATABASE_URL", "postgresql://x")
    stack, upgrade = _enter_all(GateVerdict.CURRENT, "", ["0018_a", "0034_head"], ["0034_head"])
    with stack, caplog.at_level(logging.WARNING):
        run()
    upgrade.assert_not_called()
    # CURRENT's own message is empty by contract; the log line must still say
    # what happened instead of "schema gate: ; skipping …".
    assert "database already at this image's head" in caplog.text
    assert "schema gate: ;" not in caplog.text


def test_behind_runs(monkeypatch):
    monkeypatch.setenv("FD_OPEN_DATA_MCP_DATABASE_URL", "postgresql://x")
    stack, upgrade = _enter_all(GateVerdict.BEHIND, "behind", ["0018_a", "0034_head"], ["0033_old"])
    with stack:
        run()
    upgrade.assert_called_once()


def test_ledger_missing_runs(monkeypatch):
    monkeypatch.setenv("FD_OPEN_DATA_MCP_DATABASE_URL", "postgresql://x")
    stack, upgrade = _enter_all(GateVerdict.LEDGER_MISSING, "missing", ["0018_a", "0034_head"], [])
    with stack:
        run()
    upgrade.assert_called_once()


def test_gate_failure_fail_closed(monkeypatch):
    monkeypatch.setenv("FD_OPEN_DATA_MCP_DATABASE_URL", "postgresql://x")
    sd = _chain(["0018_a", "0034_head"])
    engine = MagicMock()
    engine.connect.return_value.__enter__.return_value = MagicMock()
    with patch("fd_open_data_mcp.db.evaluate_schema_gate", side_effect=RuntimeError("DB unreachable")), \
         patch("alembic.script.ScriptDirectory", MagicMock(from_config=MagicMock(return_value=sd))), \
         patch("fd_open_data_mcp.db.migrate_stage._lock_engine", return_value=engine):
        with pytest.raises(RuntimeError, match="DB unreachable"):
            run()


def test_ahead_unknown_logs_warning(caplog, monkeypatch):
    monkeypatch.setenv("FD_OPEN_DATA_MCP_DATABASE_URL", "postgresql://x")
    stack, upgrade = _enter_all(GateVerdict.AHEAD_UNKNOWN, "ahead", ["0018_a", "0034_head"], ["0035_new"])
    with stack:
        with caplog.at_level(logging.WARNING):
            run()
    assert any("0035_new" in r.message and "0034_head" in r.message for r in caplog.records)