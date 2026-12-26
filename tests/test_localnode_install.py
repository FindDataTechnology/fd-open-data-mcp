"""本地节点一条命令安装（launchd / systemd --user）：纯离线单测，用假 runner 不碰系统。"""
from __future__ import annotations

import json
import os
import plistlib
from types import SimpleNamespace

import pytest

from fd_open_data_mcp.localnode import cli as C
from fd_open_data_mcp.localnode import install as I


class _Recorder:
    def __init__(self, *, fail_on: str | None = None, fail_rc: int = 5):
        self.calls: list[list[str]] = []
        self.fail_on = fail_on
        self.fail_rc = fail_rc

    def __call__(self, argv):
        argv = list(argv)
        self.calls.append(argv)
        rc = self.fail_rc if self.fail_on and self.fail_on in " ".join(argv) else 0
        return SimpleNamespace(returncode=rc, stdout="", stderr="boom" if rc else "")


def test_collect_env_captures_only_localnode_knobs():
    env = {
        "FD_OPEN_DATA_MCP_DATABASE_URL": "postgresql://fd@db/fd_open_data",
        "FD_DISPLAY_TZ": "Asia/Shanghai",
        "FD_LOCAL_NODE_ROOT": "/ignored",
        "MCP_BEARER_TOKEN": "secret-token",
        "HOME": "/Users/x",
        "AWS_SECRET_ACCESS_KEY": "never",
        "FD_EMPTY": "",
    }
    got = I.collect_env(env)
    assert got == {
        "FD_OPEN_DATA_MCP_DATABASE_URL": "postgresql://fd@db/fd_open_data",
        "FD_DISPLAY_TZ": "Asia/Shanghai",
        "MCP_BEARER_TOKEN": "secret-token",
    }


def test_darwin_install_writes_wrapper_plist_and_loads(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    root = tmp_path / "node"
    home = tmp_path / "home"
    rec = _Recorder()
    env = {
        "FD_OPEN_DATA_MCP_DATABASE_URL": "postgresql://fd@db/fd_open_data",
        "FD_DISPLAY_TZ": "Asia/Shanghai",
        "MCP_BEARER_TOKEN": "tok",
        "UNRELATED": "nope",
    }
    res = I.install_local_node(
        root=root, label="cloud.finddata.localnode-test", interval_minutes=7,
        python_exe="/opt/venv/bin/python", repo_dir=repo, platform_name="darwin",
        home=home, run_command=rec, env=env)
    assert res["ok"] is True and res["node_initialized"] is True
    plan = res["plan"]
    wrapper = tmp_path / "node" / "bin" / I.WRAPPER_NAME
    assert plan["wrapper"] == str(wrapper) and wrapper.exists()
    assert (wrapper.stat().st_mode & 0o777) == 0o700
    text = wrapper.read_text(encoding="utf-8")
    assert "export FD_LOCAL_NODE_ROOT=" in text
    assert "export FD_OPEN_DATA_MCP_DATABASE_URL=postgresql://fd@db/fd_open_data" in text
    assert "export MCP_BEARER_TOKEN=tok" in text
    assert "UNRELATED" not in text
    assert "run-due --root" in text
    assert "cd " in text and "/opt/venv/bin/python" in text
    # node.json 有默认展示时区 / scheduler
    manifest = json.loads((root / "node.json").read_text(encoding="utf-8"))
    assert manifest["display_tz"] == "Asia/Shanghai"
    assert manifest["scheduler"]["cron_tz"] == "UTC"

    plist_file = home / "Library" / "LaunchAgents" / "cloud.finddata.localnode-test.plist"
    assert plist_file.exists() and (plist_file.stat().st_mode & 0o777) == 0o600
    obj = plistlib.loads(plist_file.read_bytes())
    assert obj["Label"] == "cloud.finddata.localnode-test"
    assert obj["ProgramArguments"] == [str(wrapper)]
    assert obj["WorkingDirectory"] == str(repo)
    assert obj["StartInterval"] == 420
    assert obj["StandardOutPath"].endswith("localnode.out.log")
    assert obj["EnvironmentVariables"]["FD_LOCAL_NODE_ROOT"] == str(root)

    calls = [" ".join(c) for c in rec.calls]
    assert any(c.startswith("launchctl bootout ") for c in calls)
    assert any(c.startswith("launchctl bootstrap ") and str(plist_file) in c for c in calls)
    assert any(c.startswith("launchctl enable ") for c in calls)


def test_install_reports_bootstrap_failure(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    rec = _Recorder(fail_on="bootstrap")
    res = I.install_local_node(
        root=tmp_path / "node", label="cloud.finddata.localnode-fail",
        python_exe="/venv/bin/python", repo_dir=repo, platform_name="darwin",
        home=tmp_path / "home", run_command=rec, env={})
    assert res["ok"] is False and res["errors"]
    assert "launchctl bootstrap failed" in res["errors"][0]
    # 文件已落盘，便于排查/重试
    assert (tmp_path / "home" / "Library" / "LaunchAgents" /
            "cloud.finddata.localnode-fail.plist").exists()


def test_no_start_writes_files_without_loading(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    rec = _Recorder()
    res = I.install_local_node(root=tmp_path / "node", label="cloud.finddata.localnode-nostart",
                               python_exe="/venv/bin/python", repo_dir=repo, platform_name="darwin",
                               home=tmp_path / "home", run_command=rec, env={}, start=False)
    assert res["ok"] is True and res["started"] is False
    assert rec.calls == []
    assert (tmp_path / "home" / "Library" / "LaunchAgents" /
            "cloud.finddata.localnode-nostart.plist").exists()


def test_dry_run_writes_nothing(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    root = tmp_path / "node"
    res = I.install_local_node(
        root=root, label="cloud.finddata.localnode-dry", python_exe="/venv/bin/python",
        repo_dir=repo, dry_run=True, platform_name="darwin", home=tmp_path / "home",
        env={"FD_DISPLAY_TZ": "UTC"})
    assert res["ok"] is True and res["dry_run"] is True
    assert not root.exists()
    assert res["plan"]["unit"].endswith("cloud.finddata.localnode-dry.plist")
    assert any(c.get("dry_run") for c in res["commands"])


def test_uninstall_removes_timer_and_wrapper_keeps_node(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    root = tmp_path / "node"
    home = tmp_path / "home"
    label = "cloud.finddata.localnode-rm"
    rec = _Recorder()
    I.install_local_node(root=root, label=label, python_exe="/venv/bin/python", repo_dir=repo,
                         platform_name="darwin", home=home, run_command=rec, env={})
    assert I.wrapper_path(root).exists()
    plist_file = I.plist_path(label, home=home)
    assert plist_file.exists()

    rec2 = _Recorder()
    out = I.uninstall_local_node(label=label, root=root, platform_name="darwin",
                                 home=home, run_command=rec2)
    assert out["ok"] is True
    assert not plist_file.exists()
    assert not I.wrapper_path(root).exists()
    assert (root / "node.json").exists()
    assert any("launchctl bootout" in " ".join(c) for c in rec2.calls)


def test_linux_install_writes_systemd_units_and_enables_timer(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    root = tmp_path / "node"
    home = tmp_path / "home"
    label = "cloud.finddata.localnode-linux"
    rec = _Recorder()
    res = I.install_local_node(root=root, label=label, interval_minutes=15,
                               python_exe="/venv/bin/python", repo_dir=repo,
                               platform_name="linux", home=home, run_command=rec, env={})
    assert res["ok"] is True
    unit_dir = home / ".config" / "systemd" / "user"
    service = unit_dir / f"{label}.service"
    timer = unit_dir / f"{label}.timer"
    assert service.exists() and timer.exists()
    svc = service.read_text(encoding="utf-8")
    assert "Type=oneshot" in svc
    assert f"ExecStart={I.wrapper_path(root)}" in svc
    assert f"WorkingDirectory={repo}" in svc
    tmr = timer.read_text(encoding="utf-8")
    assert "OnUnitActiveSec=15min" in tmr
    assert f"Unit={label}.service" in tmr
    calls = [" ".join(c) for c in rec.calls]
    assert "systemctl --user daemon-reload" in calls
    assert f"systemctl --user enable --now {label}.timer" in calls

    out = I.uninstall_local_node(label=label, root=root, platform_name="linux",
                                 home=home, run_command=_Recorder())
    assert out["ok"] is True
    assert not service.exists() and not timer.exists()
    assert not I.wrapper_path(root).exists()


def test_invalid_label_and_interval_raise():
    with pytest.raises(ValueError):
        I.install_local_node(label="bad/label", platform_name="darwin")
    with pytest.raises(ValueError):
        I.install_local_node(label="ok-label", interval_minutes=0, platform_name="darwin")
    with pytest.raises(ValueError):
        I.install_local_node(label="ok-label", interval_minutes=24 * 60 + 1, platform_name="darwin")
    with pytest.raises(ValueError):
        I.install_local_node(label="ok-label", platform_name="plan9")


def test_cli_install_dry_run_json(tmp_path, capsys):
    repo = tmp_path / "repo"
    repo.mkdir()
    rc = C.main(["install", "--root", str(tmp_path / "node"),
                 "--label", "cloud.finddata.localnode-cli", "--repo", str(repo),
                 "--dry-run", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["dry_run"] is True and out["ok"] is True
    assert out["plan"]["label"] == "cloud.finddata.localnode-cli"