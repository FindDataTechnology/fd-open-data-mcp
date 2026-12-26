"""本地节点目录（ai-native-substrate W3）。

``~/.finddata/node`` 是这台机器作为「本地节点」的根：

    <root>/node.json       节点清单（node_id、DB 入口、MCP 地址、展示时区）
    <root>/state/          节点状态（预留：心跳、租约）
    <root>/work/cards/     render-cards 产出的 facet run-card/1（一个任务一张）
    <root>/runs.jsonl      run-due 的追加账本

只在用户目录里写自己的文件，不碰 ~/.finddata/layers（那是 L1/L2 数据集根）。
"""
from __future__ import annotations

import json
import os
import socket
from datetime import datetime, timezone
from pathlib import Path

from fd_open_data_mcp.localnode.runner import list_tasks_with_schedule, node_root
from fd_open_data_mcp.localnode.schedule import display_tz_name
from fd_open_data_mcp.localnode.workcard import crawl_task_card

NODE_SCHEMA = "fd-local-node/v1"
NODE_MANIFEST_NAME = "node.json"
DEFAULT_MCP_PORT = 8765


def _iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def manifest_path(root=None) -> Path:
    return node_root(root) / NODE_MANIFEST_NAME


def load_node(root=None) -> dict | None:
    path = manifest_path(root)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def init_local_node(root=None, *, node_id: str | None = None,
                    layers_root: str | None = None, bind_host: str = "127.0.0.1",
                    bind_port: int = DEFAULT_MCP_PORT, display_tz: str | None = None,
                    force: bool = False) -> dict:
    """建（或复用）本地节点目录 + 写 ``node.json``；已存在且没 force 时不覆盖。"""
    root_path = node_root(root)
    for sub in ("state", "work/cards"):
        (root_path / sub).mkdir(parents=True, exist_ok=True)
    path = root_path / NODE_MANIFEST_NAME
    if path.exists() and not force:
        return {"created": False, "path": str(path), "node": load_node(root)}
    layers = (layers_root or os.environ.get("FD_LAYERS_ROOT") or "~/.finddata/layers")
    manifest = {
        "schema": NODE_SCHEMA,
        "node_id": node_id or f"local-{socket.gethostname()}",
        "created_at": _iso_now(),
        "node_root": str(root_path),
        "layers_root": str(Path(layers).expanduser()),
        "display_tz": display_tz or display_tz_name(),
        "mcp": {"host": bind_host, "port": int(bind_port), "path": "/mcp"},
        "db": {"dsn_env": "FD_OPEN_DATA_MCP_DATABASE_URL"},
        "scheduler": {"hosts": ["facet-work-tool-executor", "cron", "launchd"], "cron_tz": "UTC"},
    }
    path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"created": True, "path": str(path), "node": manifest}


def render_work_cards(session, *, root=None, owner_kind: str | None = None,
                      owner_id: str | None = None, now=None,
                      tz: str | None = None) -> dict:
    """把所有周期任务渲染成 ``<root>/work/cards/fd-crawl-task-<id>.json``。

    只增删自己命名空间（``fd-crawl-task-*.json``）的文件：一次性任务、被删掉的
    任务对应的旧卡会被清掉；别的卡不动。
    """
    cards_dir = node_root(root) / "work" / "cards"
    cards_dir.mkdir(parents=True, exist_ok=True)
    tasks = list_tasks_with_schedule(session, now=now, owner_kind=owner_kind,
                                     owner_id=owner_id, tz=tz)
    cards, written = [], []
    for task in tasks:
        card = crawl_task_card(task, now=now, tz=tz)
        if card is None or task.get("status") in ("blocked", "rejected"):
            continue
        path = cards_dir / f"{card['id']}.json"
        path.write_text(json.dumps(card, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        cards.append(card)
        written.append(str(path))
    keep = {f"{card['id']}.json" for card in cards}
    removed = []
    for path in sorted(cards_dir.glob("fd-crawl-task-*.json")):
        if path.name not in keep:
            path.unlink()
            removed.append(str(path))
    return {"dir": str(cards_dir), "cards": cards, "written": written, "removed": removed}