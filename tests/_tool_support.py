"""Test helpers for the face-scoped MCP registration architecture.

Control-plane and retired management handlers are plain Python functions, not
MCP tools. They live in their domain modules and are collected in
``fd_open_data_mcp.control_plane.CONTROL_HANDLERS``; tests call them directly
through ``internal_tool`` / ``call_internal``.
"""
from __future__ import annotations

import importlib
import os
from contextlib import contextmanager


def internal_tool(name: str):
    """Return a control-plane or retired helper by name (never an MCP tool)."""
    from fd_open_data_mcp.control_plane import CONTROL_HANDLERS

    if name in CONTROL_HANDLERS:
        return CONTROL_HANDLERS[name]
    intake = importlib.import_module("fd_open_data_mcp.intake_tools")
    fn = getattr(intake, name, None)
    if callable(fn) and name in {"crawl_tasks", "crawl_task", "crawl_result", "crawl_run_task"}:
        return fn
    raise KeyError(f"no internal tool implementation found for {name!r}")


def call_internal(name: str, arguments: dict | None = None):
    """Invoke a retired or ops-only handler implementation directly."""
    fn = internal_tool(name)
    return fn(**(arguments or {}))


@contextmanager
def server_face(face: str):
    """Reload ``fd_open_data_mcp.server`` under ``face`` and restore afterwards."""
    from fd_open_data_mcp import public_face
    from fd_open_data_mcp import server as server_module

    original = os.environ.get(public_face.FACE_ENV)
    os.environ[public_face.FACE_ENV] = face
    try:
        yield importlib.reload(server_module)
    finally:
        if original is None:
            os.environ.pop(public_face.FACE_ENV, None)
        else:
            os.environ[public_face.FACE_ENV] = original
        importlib.reload(server_module)