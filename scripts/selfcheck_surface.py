#!/usr/bin/env python3
"""工具面自证——薄入口，判据在 `fd_open_data_protocol.surface_selfcheck`。

主面 manifest（仓根 `tool-surface.json`）↔ 默认 server 运行时双向一致；
公开只读切面由 market-public 部署形态另行核。
"""

from __future__ import annotations

import sys
from pathlib import Path

from fd_open_data_protocol.surface_selfcheck import run_selfcheck

REPO = Path(__file__).resolve().parents[1]


def build_server():
    from fd_open_data_mcp.server import mcp

    return mcp


if __name__ == "__main__":
    sys.exit(run_selfcheck(manifest_path=REPO / "tool-surface.json", repo_root=REPO, build_server=build_server))
