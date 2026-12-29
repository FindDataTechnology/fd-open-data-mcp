"""W4 的其他系统面：gateway face 草案 + pack skill 与 consumer 面单一真源同步。"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def _load_generator():
    spec = importlib.util.spec_from_file_location("gen_gateway_face", REPO / "scripts" / "gen_gateway_face.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_gateway_face_and_skill_are_in_sync_with_consumer_declaration():
    gen = _load_generator()
    consumer = json.loads((REPO / "fd_open_data_mcp" / "tool-surface.consumer.json").read_text(encoding="utf-8"))
    manifest = json.loads((REPO / "tool-surface.json").read_text(encoding="utf-8"))

    face_text = (REPO / "faces" / "open-data.yaml").read_text(encoding="utf-8")
    assert face_text == gen.render_face()  # 漂移即红（跑 python scripts/gen_gateway_face.py 重生成）
    assert gen.main(["--check"]) == 0
    assert not (REPO / "faces" / "fd-open-data-agent.yaml").exists()

    # 网关自己的词表：face 名 + mcp-<face>-execute（与 faces/quant.yaml 同形）；is_enabled 先关着
    assert "face: open-data" in face_text
    assert "required_scopes:\n  - mcp-open-data-execute\n" in face_text
    assert "is_enabled: false" in face_text
    assert "audience: line-customer" in face_text and "exposure: internal" in face_text
    # 细粒度 data scope 仍在服务内 tool-surface.json 的 scopes 词表里（GrantAuthMiddleware 用），
    # 网关清单的 required_scopes 只放网关词表那一条
    import yaml

    parsed = yaml.safe_load(face_text)
    assert parsed["required_scopes"] == ["mcp-open-data-execute"]
    for scope in ("data:read", "data:crawl:request"):
        assert scope in manifest["scopes"]
    # 每个 commercial 工具都在 face 里（一条一行），数量 = consumer 预算
    for item in consumer["tools"]:
        assert f"tool_name: {item['name']}," in face_text
    assert face_text.count("tool_name:") == manifest["max_consumer_tools"] == len(consumer["tools"])

    skill_text = (REPO / "skills" / "fd-open-data" / "SKILL.md").read_text(encoding="utf-8")
    assert skill_text == gen.render_skill()
    assert f"{len(consumer['tools'])} 个工具" in skill_text
    assert "crawl_request" in skill_text and "capabilities" in skill_text and "dry_run" in skill_text
    # 规则要点不能丢：UTC 人话排期 / 先 probe 再 request / 云采集是内置能力
    assert "人话" in skill_text and "先 probe 再 request" in skill_text and "内置能力" in skill_text

def test_gateway_face_manifest_passes_gateway_schema():
    """用 fd-mcp-registry 自己的 FaceManifest schema 校验（仓库不在本机时跳过）。"""
    import subprocess
    import sys

    registry = Path.home() / "finddata" / "fd-mcp-registry"
    schema = registry / "registry" / "schemas" / "face_manifest.py"
    if not schema.exists():
        import pytest

        pytest.skip("fd-mcp-registry not checked out next to this repo")
    code = (
        "import sys; sys.path.insert(0, %r);"
        "from registry.schemas.face_manifest import load_face_manifest;"
        "m = load_face_manifest(%r);"
        "assert m.face == 'open-data' and m.path == '/virtual/open-data';"
        "assert m.required_scopes == ['mcp-open-data-execute'];"
        "assert m.is_enabled is False and m.exposure == 'internal';"
        "print('GATEWAY SCHEMA OK', len(m.tools), 'tools')"
    ) % (str(registry), str(REPO / "faces" / "open-data.yaml"))
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert "GATEWAY SCHEMA OK" in out.stdout
