"""``POST /local/rpc`` —— 单次 POST 即回的 JSON-RPC ``tools/call`` 桥（facet work tool executor 用）。

facet kernel 的 ``createToolExecutor``（``packages/facet-kernel/src/work.js``）每次执行只发
**一个** POST，不做 initialize / 会话握手::

    {"jsonrpc": "2.0", "id": "work-<task>", "method": "tools/call",
     "params": {"name": "crawl_run_task", "arguments": {...card.input.arguments}}}

FastMCP 的 streamable-http 端点（``/mcp``）要先握手建会话，喂不了它；这个路由把同一份
JSON-RPC 形状直接转给进程内 ``mcp.call_tool``：

- 鉴权不绕过：请求先过 ``server.GrantAuthMiddleware``（同 ``/mcp``：legacy bearer /
  delegation grant / 仅回环），``request.state.fd_auth`` 上的 Grant 再由
  ``AuthzMiddleware.on_call_tool`` 按 scope 裁决（``mcp.call_tool`` 默认跑中间件）。
  因此「谁能调哪个工具」和走 ``/mcp`` 完全同一张表；被拒时回 JSON-RPC error。
- 只服务 ``tools/call``：其它方法回 ``-32601``；坏 body 回 HTTP 400 + ``-32700``。
- 回包形状对齐 kernel：``result.content = [{type:"text", text}]``、``result.isError``；
  失败回 ``error.message``（kernel 把它写进 ``output`` 的 error 字段）。
"""
from __future__ import annotations

import json

RPC_PATH = "/local/rpc"


def _content_parts(result) -> list[dict]:
    parts: list[dict] = []
    for part in getattr(result, "content", None) or []:
        text = getattr(part, "text", None)
        if isinstance(text, str):
            parts.append({"type": "text", "text": text})
    if not parts:
        structured = getattr(result, "structured_content", None)
        if structured is not None:
            parts.append({"type": "text", "text": json.dumps(structured, ensure_ascii=False, default=str)})
    return parts


def register_tool_rpc_route(mcp, path: str = RPC_PATH) -> None:
    """把 ``POST /local/rpc`` 挂到 FastMCP 的 HTTP 面（stdio 无 HTTP，跳过）。"""
    if not hasattr(mcp, "custom_route"):
        return
    from starlette.responses import JSONResponse

    def _error(rid, code: int, message: str, *, status: int = 200):
        return JSONResponse(
            {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}},
            status_code=status,
        )

    @mcp.custom_route(path, methods=["POST"])
    async def tool_rpc(request):  # noqa: ANN001 - ASGI boundary
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return _error(None, -32700, "parse error: body must be JSON", status=400)
        rid = body.get("id") if isinstance(body, dict) else None
        if not isinstance(body, dict) or body.get("method") != "tools/call":
            return _error(rid, -32601, "only JSON-RPC tools/call is served here")
        params = body.get("params")
        if not isinstance(params, dict):
            return _error(rid, -32602, "tools/call needs params")
        name = params.get("name")
        if not isinstance(name, str) or not name.strip():
            return _error(rid, -32602, "tools/call needs params.name")
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return _error(rid, -32602, "tools/call params.arguments must be an object")

        from fastmcp.exceptions import ToolError

        try:
            result = await mcp.call_tool(name.strip(), dict(arguments))
        except ToolError as exc:
            # e.g. permission_denied from AuthzMiddleware — same gate as /mcp.
            return _error(rid, -32000, str(exc))
        except Exception as exc:  # noqa: BLE001 - JSON-RPC boundary: never leak a 500
            return _error(rid, -32603, f"tool call failed: {exc}")
        return JSONResponse({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "content": _content_parts(result),
                "isError": bool(getattr(result, "is_error", False)),
            },
        })