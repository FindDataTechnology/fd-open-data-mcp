"""``python -m fd_open_data_mcp.localnode`` —— 本地节点 CLI（ai-native-substrate W3）。

    init           建 ~/.finddata/node（node.json + state/ + work/cards/）
    show           看节点清单
    schedule       把自己名下 CrawlTask 的排期翻成人话（UTC + 本地）
    render-cards   把周期任务渲染成 facet run-card/1（<root>/work/cards/*.json）
    run-due        执行所有到期任务（dry-run 只列不跑），写 runs.jsonl 账本
"""
from __future__ import annotations

import argparse
import json
import sys

from fd_open_data_mcp.localnode import node as node_mod
from fd_open_data_mcp.localnode import runner
from fd_open_data_mcp.localnode.schedule import schedule_view


def _session():
    from fd_open_data_mcp.db import get_database

    return get_database().get_session()


def _add_scope_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--root", default=None, help="节点根目录（默认 $FD_LOCAL_NODE_ROOT 或 ~/.finddata/node）")
    parser.add_argument("--owner-kind", default=None)
    parser.add_argument("--owner-id", default=None)
    parser.add_argument("--now", default=None, help="覆盖当前时间（ISO，测试/演练用）")
    parser.add_argument("--tz", default=None, help="展示时区（默认 $FD_DISPLAY_TZ 或 Asia/Shanghai）")


def _print_schedule_table(rows: list[dict]) -> None:
    if not rows:
        print("（没有任务）")
        return
    for row in rows:
        view = row["schedule"]
        due = row.get("due") or {}
        flag = "  ← 到期" if due.get("due") else ""
        label = row.get("label") or row.get("source") or "-"
        print(f"#{row['id']}  {label}  [{row.get('status')}]")
        print(f"    排期: {view['human']}")
        print(f"    下次: UTC {view['next_run_utc'] or '-'} / 本地 {view['next_run_local'] or '-'}{flag}")


def _cmd_init(args) -> int:
    out = node_mod.init_local_node(
        args.root, node_id=args.node_id, layers_root=args.layers_root,
        bind_host=args.bind_host, bind_port=args.bind_port,
        display_tz=args.display_tz, force=args.force)
    node = out["node"] or {}
    verb = "已创建" if out["created"] else "已存在（未覆盖）"
    print(f"本地节点 {verb}: {node.get('node_id')}")
    print(f"  清单: {out['path']}")
    print(f"  DB:   环境变量 {node.get('db', {}).get('dsn_env')}")
    print(f"  MCP:  http://{node.get('mcp', {}).get('host')}:{node.get('mcp', {}).get('port')}{node.get('mcp', {}).get('path')}")
    print(f"  时区: 展示 {node.get('display_tz')} / 排期 UTC（cron 从不写裸 cron）")
    return 0


def _cmd_show(args) -> int:
    node = node_mod.load_node(args.root)
    if node is None:
        print(f"未初始化：{node_mod.manifest_path(args.root)} 不存在", file=sys.stderr)
        return 1
    print(json.dumps(node, ensure_ascii=False, indent=2))
    return 0


def _cmd_schedule(args) -> int:
    s = _session()
    try:
        rows = runner.list_tasks_with_schedule(
            s, now=args.now, owner_kind=args.owner_kind, owner_id=args.owner_id, tz=args.tz)
    finally:
        s.close()
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2, default=str))
    else:
        _print_schedule_table(rows)
    return 0


def _cmd_render_cards(args) -> int:
    s = _session()
    try:
        out = node_mod.render_work_cards(
            s, root=args.root, owner_kind=args.owner_kind, owner_id=args.owner_id,
            now=args.now, tz=args.tz)
    finally:
        s.close()
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
    else:
        print(f"工作卡目录: {out['dir']}")
        print(f"  写出 {len(out['written'])} 张，清理 {len(out['removed'])} 张")
        for card in out["cards"]:
            print(f"  - {card['id']}  {card['title']}  cadence={card['cadence']['cron']} ({card['cadence']['tz']})")
    return 0


def _cmd_run_due(args) -> int:
    s = _session()
    try:
        out = runner.run_due(
            s, now=args.now, owner_kind=args.owner_kind, owner_id=args.owner_id,
            root=args.root, dry_run=args.dry_run, tz=args.tz)
    finally:
        s.close()
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
        return 0
    print(f"now={out['now']}  到期 {out['due_count']} 条  dry_run={out['dry_run']}")
    for item in out["due"]:
        print(f"  到期 #{item['id']} {item.get('label') or '-'}  {item['schedule']['human']}")
    for rec in out["executed"]:
        print(f"  执行 #{rec['task_id']} → {rec['status']}"
              f"{' outcome=' + rec['outcome'] if rec.get('outcome') else ''}"
              f"{' reason=' + str(rec['reason']) if rec.get('reason') else ''}"
              f"  下一窗口 UTC {rec.get('next_run_utc') or '-'}")
    print(f"账本: {out['ledger']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m fd_open_data_mcp.localnode")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="初始化本地节点目录")
    p_init.add_argument("--root", default=None)
    p_init.add_argument("--node-id", default=None)
    p_init.add_argument("--layers-root", default=None)
    p_init.add_argument("--bind-host", default="127.0.0.1")
    p_init.add_argument("--bind-port", type=int, default=node_mod.DEFAULT_MCP_PORT)
    p_init.add_argument("--display-tz", default=None)
    p_init.add_argument("--force", action="store_true")
    p_init.set_defaults(func=_cmd_init)

    p_show = sub.add_parser("show", help="看节点清单")
    p_show.add_argument("--root", default=None)
    p_show.set_defaults(func=_cmd_show)

    p_sched = sub.add_parser("schedule", help="任务排期（人话 + UTC + 本地）")
    _add_scope_args(p_sched)
    p_sched.add_argument("--json", action="store_true")
    p_sched.set_defaults(func=_cmd_schedule)

    p_cards = sub.add_parser("render-cards", help="渲染 facet run-card/1")
    _add_scope_args(p_cards)
    p_cards.add_argument("--json", action="store_true")
    p_cards.set_defaults(func=_cmd_render_cards)

    p_due = sub.add_parser("run-due", help="执行到期任务")
    _add_scope_args(p_due)
    p_due.add_argument("--dry-run", action="store_true")
    p_due.add_argument("--json", action="store_true")
    p_due.set_defaults(func=_cmd_run_due)
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args) or 0)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())