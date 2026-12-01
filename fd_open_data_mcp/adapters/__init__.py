"""Per-function adapter registry: concrete param-building + value-extraction per
``(source, command)``, shared by ``read()`` dispatch and the bulk crawl executor.

Replaces the best-effort ``_build_params`` / ``_extract_value`` in
``fetch/dispatch.py`` (design.md D4). Seeded by porting per-function logic from the
``scraw-*`` projects (akshare first - tasks 2.2/2.3). Where no adapter is registered,
callers fall back to the legacy best-effort mapping (coexistence during migration).

An adapter is registered for a ``(source, command)`` key and implements two methods:

  ``build_params(fn, identifier, date, binding) -> dict``
      Build the concrete kwargs for the upstream callable. ``fn`` is the
      ``Function`` row (with ``.parameters``); ``identifier`` is the per-source
      entity id; ``binding`` is the ``ConceptBinding`` (its ``.column.name`` is used
      for indicator-style params, e.g. wbgapi ``indicator=column.name``).

  ``extract_value(result, column_name, date, identifier=None) -> value | None``
      Pull the value for ``(date, column_name)`` from the upstream result.
      ``identifier`` is the resolved per-source entity id; rank-frame adapters
      (no date axis, one row per entity) use it to pick their row.

An optional ``call(command, params)`` method wraps the upstream callable (e.g. with a
native timeout + retry); ``fetch/runner.py`` opts into it when present.

Dispatch checks ``adapter_for(source, command)``; if present it delegates, otherwise
it uses the legacy best-effort path. This keeps working reads from regressing while
adapters are ported one function at a time.
"""
from __future__ import annotations

from typing import Any, Optional, Protocol

# Typed loosely to avoid an import cycle with fetch.dispatch / models.
FunctionLike = Any
BindingLike = Any


class Adapter(Protocol):
    """Per-function fetch mechanics: param mapping + value extraction."""

    def build_params(
        self, fn: FunctionLike, identifier: str, date: str, binding: BindingLike,
    ) -> dict: ...

    def extract_value(
        self, result: Any, column_name: str, date: str, identifier: Optional[str] = None,
    ) -> Any: ...


_REGISTRY: dict[tuple[str, str], Adapter] = {}


def register(source: str, command: str, adapter: Adapter) -> Adapter:
    """Register an adapter for a ``(source, command)`` key (idempotent overwrite)."""
    _REGISTRY[(source, command)] = adapter
    return adapter


def adapter_for(source: str, command: str) -> Optional[Adapter]:
    """Return the registered adapter for ``(source, command)``, or ``None``."""
    return _REGISTRY.get((source, command))


def has_adapter(source: str, command: str) -> bool:
    """Whether a registered adapter exists for ``(source, command)``."""
    return (source, command) in _REGISTRY


def registered() -> list[tuple[str, str]]:
    """All registered ``(source, command)`` keys (for introspection/debugging)."""
    return sorted(_REGISTRY.keys())


# Load akshare adapters so they register at package import. Imported last so
# `register` is defined before akshare.py imports it (no cycle).
from fd_open_data_mcp.adapters import akshare as _akshare_adapters  # noqa: E402,F401

# Load wbgapi adapters (WDI indicator/economy fetch). Unconditional: the module
# has no top-level third-party imports (pandas is lazy, wbgapi itself is only
# imported lazily by fetch/runner.run_wbgapi at call time), so it is safe in
# every environment that imports the adapters package. Without this the
# fetch_handler legacy fallback builds {symbol, date} which run_wbgapi rejects
# ("get_indicator_data needs indicator + economy").
from fd_open_data_mcp.adapters import wbgapi as _wbgapi_adapters  # noqa: E402,F401

# Price-history adapters (multi-asset-trading): daily windows over
# yfinance.download. Lazy w.r.t. yfinance itself, safe to import always.
from fd_open_data_mcp.adapters import yfinance_prices as _yfinance_prices  # noqa: E402,F401

# Load cnreport adapters (optional - requires fd-cn-report/cnreport_tools).
# Guarded so environments without fd-cn-report (e.g. the scraw crawler image)
# don't fail to import the whole adapters package; the cn-report source is
# simply unavailable there.
try:
    from fd_open_data_mcp.adapters import cnreport as _cnreport_adapters  # noqa: E402,F401
except ImportError:
    pass

# Load datacommons adapters (optional - requires fd-datacommons). Same guard as
# cn-report: environments without the package simply lack the datacommons source.
try:
    from fd_open_data_mcp.adapters import datacommons as _dc_adapters  # noqa: E402,F401
except ImportError:
    pass
