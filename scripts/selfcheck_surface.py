#!/usr/bin/env python3
"""工具面自证——薄入口，判据在 `fd_open_data_protocol.surface_selfcheck`。

主面 manifest（仓根 `tool-surface.json`）↔ 各工具面运行时并集的工具名双向一致：
consumer（8）∪ local（1）== 9 个 live manifest 工具；public（6）是 consumer 的只读子集。
旧实现先注册 120 个再裁剪，manifest 也登记历史兼容名；该架构已删除。

验证时按 face 各 reload 一次 server，取并集名称集合交给共享判据，避免把默认
consumer（8）误报成「manifest 多声明」。
"""

from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path

from fd_open_data_protocol.surface_selfcheck import run_selfcheck

REPO = Path(__file__).resolve().parents[1]


class _AllLiveFaces:
    """Minimal server adapter whose ``list_tools`` returns consumer ∪ local."""

    async def list_tools(self):
        from fd_open_data_mcp import public_face
        from fd_open_data_mcp import server as server_module

        names = {}
        original = os.environ.get(public_face.FACE_ENV)
        try:
            for face in ("consumer", "local"):
                os.environ[public_face.FACE_ENV] = face
                mcp = importlib.reload(server_module).mcp
                for tool in await mcp.list_tools():
                    names[tool.name] = tool
        finally:
            if original is None:
                os.environ.pop(public_face.FACE_ENV, None)
            else:
                os.environ[public_face.FACE_ENV] = original
            importlib.reload(server_module)
        return list(names.values())


def build_server():
    return _AllLiveFaces()


if __name__ == "__main__":
    sys.exit(run_selfcheck(
        manifest_path=REPO / "tool-surface.json",
        repo_root=REPO,
        build_server=build_server,
    ))