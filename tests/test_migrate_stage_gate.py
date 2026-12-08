"""Tests for migrate_stage's schema-gate-before-migration behavior."""
from __future__ import annotations

import logging
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

import pytest

from fd_open_data_mcp.db import GateVerdict, evaluate_schema_gate
from fd_open_data_mcp.db.migrate_stage import main, run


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


def test_current_skips(caplog, monkeypatch):
    monkeypatch.setenv("FD_OPEN_DATA_MCP_DATABASE_URL", "postgresql://x")
    msg = "database already at this image's head '0034_head'"
    stack, upgrade = _enter_all(GateVerdict.CURRENT, msg, ["0018_a", "0034_head"], ["0034_head"])
    with stack:
        with caplog.at_level(logging.WARNING):
            run()
    upgrade.assert_not_called()
    messages = [r.message for r in caplog.records]
    # CURRENT 分支不得再落空串消息（sha-71489e2 修复口径）：
    # 日志须含链头修订名，且不能出现 "schema gate: ;" 空段。
    assert any("0034_head" in m for m in messages)
    assert not any("schema gate: ;" in m for m in messages)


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
        # main() 把异常收敛为非零退出码（fail-closed，initContainer 退出 1）。
        assert main() == 1


def test_ahead_unknown_logs_warning(caplog, monkeypatch):
    monkeypatch.setenv("FD_OPEN_DATA_MCP_DATABASE_URL", "postgresql://x")
    stack, upgrade = _enter_all(GateVerdict.AHEAD_UNKNOWN, "ahead", ["0018_a", "0034_head"], ["0035_new"])
    with stack:
        with caplog.at_level(logging.WARNING):
            run()
    assert any("0035_new" in r.message and "0034_head" in r.message for r in caplog.records)


def test_main_returns_zero_on_skip(monkeypatch):
    """跳过迁移的分支经 main() 收敛为 exit 0。"""
    monkeypatch.setenv("FD_OPEN_DATA_MCP_DATABASE_URL", "postgresql://x")
    stack, _upgrade = _enter_all(
        GateVerdict.CURRENT, "at head", ["0018_a", "0034_head"], ["0034_head"]
    )
    with stack:
        assert main() == 0


def test_gate_pure_verdicts():
    """纯函数判定口径：CURRENT / AHEAD_UNKNOWN / BEHIND / LEDGER_MISSING 四态。"""
    chain = ["0018_a", "0033_old", "0034_head"]

    verdict, _ = evaluate_schema_gate(["0034_head"], chain)
    assert verdict is GateVerdict.CURRENT

    verdict, msg = evaluate_schema_gate(["0035_new"], chain)
    assert verdict is GateVerdict.AHEAD_UNKNOWN
    assert "not in the alembic chain" in msg

    verdict, _ = evaluate_schema_gate(["0033_old"], chain)
    assert verdict is GateVerdict.BEHIND

    verdict, _ = evaluate_schema_gate([], chain)
    assert verdict is GateVerdict.LEDGER_MISSING
