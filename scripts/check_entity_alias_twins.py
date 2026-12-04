"""Thin shim: the probe lives in the installed package so the runtime image can
run it (``python -m fd_open_data_mcp.alias_twins_probe``). See that module for
the criterion and the rejection-hardening notes."""
from __future__ import annotations

import sys

from fd_open_data_mcp.alias_twins_probe import (  # noqa: F401
    check,
    main,
)

if __name__ == "__main__":
    sys.exit(main())
