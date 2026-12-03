"""_find_script must locate the eviction script where the image puts it.

The probe originally resolved the script relative to its own __file__, which
only works from a repo checkout. In the scraw image the package is installed
under site-packages while the scripts are vendored at /app/scripts, so the
lookup found nothing and the probe reported cannot-judge instead of running.
"""
import os
import pathlib

from fd_open_data_mcp.probe.retention_audit import _find_script


def _mk(path: pathlib.Path) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# stub\n", encoding="utf-8")
    return path


def test_finds_script_via_env_dir(tmp_path, monkeypatch):
    d = tmp_path / "scripts"
    _mk(d / "evict_retention_window.py")
    monkeypatch.setenv("FD_SCRIPTS_DIR", str(d))
    found = _find_script()
    assert found is not None and found.name == "evict_retention_window.py"


def test_returns_none_when_absent(tmp_path, monkeypatch):
    monkeypatch.setenv("FD_SCRIPTS_DIR", str(tmp_path / "empty"))
    # No repo checkout, no /app/scripts in the test env; env dir is empty.
    assert _find_script("no_such_script_xyz.py") is None
