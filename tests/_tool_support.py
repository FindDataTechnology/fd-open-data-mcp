"""Test helpers for the face-scoped MCP registration architecture.

Two needs:

* Control-plane / management handlers (policy, platform, source discovery,
  auth, layers, …) are no longer registered on any MCP face. Their Python
  implementations still live inside the legacy ``register_*_tools`` functions
  until the control-service extraction finishes, so tests exercise them directly
  through a capture sink.
* Retired compatibility tools (``data_stats``, ``crawl_status``,
  ``crawl_tasks``, ``source_probe``, ``source_request``) are likewise never
  registered on any MCP face and are exercised through the same capture sink.
"""
from __future__ import annotations

import importlib
import os
from contextlib import contextmanager


class _CaptureSink:
    """Minimal ``mcp`` stand-in that records every ``@sink.tool`` function."""

    def __init__(self) -> None:
        self.functions: dict[str, object] = {}

    def tool(self, name_or_fn=None, *, name=None, **kwargs):
        if callable(name_or_fn):
            self.functions[name or name_or_fn.__name__] = name_or_fn
            return name_or_fn
        literal = name_or_fn if isinstance(name_or_fn, str) else None

        def decorator(fn):
            self.functions[name or literal or fn.__name__] = fn
            return fn

        return decorator

    def __getattr__(self, item):
        # Register functions only call .tool in practice; fail loudly if a
        # future module needs another FastMCP surface.
        raise AttributeError(f"_CaptureSink does not implement {item!r}")


_REGISTRARS = (
    ("fd_open_data_mcp.intake_tools", "register_crawl_intake_tools"),
    ("fd_open_data_mcp.policy_tools", "register_policy_tools"),
    ("fd_open_data_mcp.visibility_tools", "register_visibility_tools"),
    ("fd_open_data_mcp.source_tools", "register_source_tools"),
    ("fd_open_data_mcp.dataflow_tools", "register_dataflow_tools"),
    ("fd_open_data_mcp.platform_tools", "register_platform_tools"),
    ("fd_open_data_mcp.price_supply_tools", "register_price_supply_tools"),
    ("fd_open_data_mcp.layer_tools", "register_layer_tools"),
    ("fd_open_data_mcp.auth_tools", "register_auth_tools"),
    ("fd_open_data_mcp.source_discovery_tools", "register_source_discovery_tools"),
)


def internal_tool(name: str):
    """Return a tool implementation function captured from its registrar."""
    for module_name, fn_name in _REGISTRARS:
        module = importlib.import_module(module_name)
        sink = _CaptureSink()
        getattr(module, fn_name)(sink)
        if name in sink.functions:
            return sink.functions[name]
    raise KeyError(f"no internal tool implementation found for {name!r}")


def call_internal(name: str, arguments: dict | None = None):
    """Invoke a retired or ops-only tool implementation directly."""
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
