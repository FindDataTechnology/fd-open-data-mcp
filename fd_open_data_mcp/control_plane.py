"""Control-plane handler inventory (console / control API — NOT MCP tools).

The management and internal read handlers below used to be declared as MCP
tools through ``register_*_tools(mcp)`` closures. They are administrative
operations (policy / platform / source onboarding / auth / data layers /
verticals / …), so they do not belong on the agent-facing MCP surface. Each
handler lives as an ordinary Python function in its domain module; the
投研控制台 and control API invoke them under the platform RBAC decision point.

MCP's live surface is limited to the 9 tools declared in ``tool-surface.json``
(consumer 8 + local 1) and is enforced by ``public_face`` / selfcheck.
"""
from __future__ import annotations

from importlib import import_module
from types import FunctionType
from typing import Callable

CONTROL_HANDLER_MODULES: tuple[str, ...] = (
    "fd_open_data_mcp.policy_tools",
    "fd_open_data_mcp.platform_tools",
    "fd_open_data_mcp.source_tools",
    "fd_open_data_mcp.source_discovery_tools",
    "fd_open_data_mcp.dataflow_tools",
    "fd_open_data_mcp.visibility_tools",
    "fd_open_data_mcp.coverage_tools",
    "fd_open_data_mcp.price_supply_tools",
    "fd_open_data_mcp.auth_tools",
    "fd_open_data_mcp.layer_tools",
    "fd_open_data_mcp.hotel_tools",
    "fd_open_data_mcp.restaurant_tools",
    "fd_open_data_mcp.flower_tools",
)


def _collect_handlers() -> dict[str, Callable]:
    handlers: dict[str, Callable] = {}
    for module_name in CONTROL_HANDLER_MODULES:
        module = import_module(module_name)
        for name, obj in vars(module).items():
            if name.startswith("_"):
                continue
            if isinstance(obj, FunctionType) and obj.__module__ == module.__name__:
                handlers[name] = obj
    return handlers


#: ``handler name -> plain Python callable`` (no MCP registration).
CONTROL_HANDLERS: dict[str, Callable] = _collect_handlers()


def get_control_handler(name: str) -> Callable:
    try:
        return CONTROL_HANDLERS[name]
    except KeyError:
        raise KeyError(f"unknown control-plane handler: {name!r}") from None
