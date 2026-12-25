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

    face_text = (REPO / "faces" / "fd-open-data-agent.yaml").read_text(encoding="utf-8")
    assert face_text == gen.render_face()  # 漂移即红（跑 python scripts/gen_gateway_face.py 重生成）
    assert gen.main(["--check"]) == 0

    assert "face: fd-open-data-agent" in face_text
    assert "required_scopes:" in face_text
    for scope in ("data:read", "data:crawl:request"):
        assert f"  - {scope}" in face_text
        assert scope in manifest["scopes"]
    # 每个 commercial 工具都在 face 里（一条一行），数量 = consumer 预算
    for item in consumer["tools"]:
        assert f"tool_name: {item['name']}," in face_text
    assert face_text.count("tool_name:") == manifest["max_consumer_tools"] == len(consumer["tools"])

    skill_text = (REPO / "skills" / "fd-open-data" / "SKILL.md").read_text(encoding="utf-8")
    assert skill_text == gen.render_skill()
    assert f"{len(consumer['tools'])} 个工具" in skill_text
    assert "source_probe" in skill_text and "convention_record" in skill_text
    # 规则要点不能丢：UTC 人话排期 / 先 probe 再 request / 口径约定下次取数生效
    assert "人话" in skill_text and "先 probe 再 request" in skill_text and "下次取数生效" in skill_text