"""The shared data-fetch surface exists, is light, and points at the real functions."""

from __future__ import annotations

import sys


def test_core_import_does_not_build_the_server():
    # 在子进程里验：整套跑时别的测试（如 test_data_stats_summary 的工具调用）
    # 会先把 server 留在 sys.modules，同进程断言就成了"看别人脸色"——换子进程
    # 才能证明是 core 自己不拉 server。
    import subprocess
    import sys as _sys

    code = (
        "import sys; import fd_open_data_mcp.core; "
        "sys.exit(0 if 'fd_open_data_mcp.server' not in sys.modules else 1)"
    )
    r = subprocess.run([_sys.executable, "-c", code], capture_output=True)
    assert r.returncode == 0, (
        "core import built the server:\n" + r.stderr.decode(errors="replace"))


def test_core_lazy_names_resolve_to_the_registered_functions():
    import fd_open_data_mcp.core as core
    from fd_open_data_mcp import server

    assert core.read is server.read
    assert core.read_series is server.read_series
    assert core.graph_search is server.graph_search


def test_core_direct_exports_point_at_the_shared_modules():
    import fd_open_data_mcp.core as core
    from fd_open_data_mcp.fetch.cache import read_cache, read_cache_range

    assert core.read_cache is read_cache
    assert core.read_cache_range is read_cache_range
    assert callable(core.ai_search)


def test_unknown_name_is_an_attribute_error():
    import fd_open_data_mcp.core as core

    try:
        core.not_a_real_export  # noqa: B018
    except AttributeError:
        pass
    else:  # pragma: no cover - failure path
        raise AssertionError("unknown attribute should raise AttributeError")
