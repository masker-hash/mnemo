"""MCP over HTTP：POST /mcp（JSON-RPC 主通道）、GET /mcp（能力说明 / 405 拦 SSE）。

2026-12-12（结构收口第十五刀）：从 api.create_app 整段搬出来。

为什么单拎这一块：MCP 是外部程序（Claude Code / CodeBuddy / DSH）进库的唯一门，
门里塞了三层「谁在叫」的判断——专属钥匙的名字、浏览器标识认出的品牌、调用方自报的名字，
还有一层「自报名字不合格就改记」。这些全在数据落库之前生效，写错了就把整段话记成端名。
原来它夹在 create_app 尾部，现在单独一份文件，读一遍就知道「一条 MCP 写入最后记在谁名下」。

依赖：scoped（必须全权）、ua_client / alias / clean_source / client_of（三层认名）、
handle_rpc（真正的 JSON-RPC 分发）、tools 清单。
路径、状态码、头部、日志文案一字未改。
"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

log = logging.getLogger("mnemo.api_mcp")


def register_mcp(app, *, store, scoped, ua_client, alias, clean_source,
                 client_of, handle_rpc, tools) -> None:
    st = store
    _ua_client = ua_client
    _alias = alias
    _clean_source = clean_source
    TOOLS = tools

    @app.post("/mcp")
    async def mcp_endpoint(request: Request) -> JSONResponse:
        # 2026-12-08：MCP 原来只认主令牌（auth），改成 scoped + 必须是全权，
        # 这样发给客户端的单独一把 key（acl 里 full:true）也能连，还不会把
        # 只读某个 scope 的分区令牌放进来。
        _info = scoped(request)
        if not _info["full"]:
            raise HTTPException(403, "MCP 端点只接受全权令牌")
        try:
            payload = await request.json()
        except Exception:
            return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}, status_code=400)
        # 2026-12-06（T-238）：客户端没自报名字时，把浏览器标识认出来的品牌名
        # 塞进工具参数里的 client（只在原本空着的时候塞），这样检索留痕与写入来源
        # 都能落到具体程序上；认不出来就一个字段都不动，照旧记 unknown/mcp。
        try:
            _hint = _ua_client(request.headers.get("user-agent") or "")
            # 2026-12-06（T-251）：专属钥匙上的名字最权威。CodeBuddy 会在参数里
            # 自报 "claude-code"（它是 Claude Code 改的），照它记就和日志对不上。
            _tokc = _alias(getattr(getattr(request, "state", None), "mnemo_client", "") or "")
            if _hint or _tokc:
                _items = payload if isinstance(payload, list) else [payload]
                for _it in _items:
                    if isinstance(_it, dict) and _it.get("method") == "tools/call":
                        _args = (_it.get("params") or {}).get("arguments") or {}
                        if not isinstance(_args, dict):
                            continue
                        if _tokc:
                            _self = str(_args.get("client") or _args.get("source") or "").strip()
                            if _self != _tokc:
                                log.info("mcp 客户端自报 %r，按专属钥匙改记为 %s",
                                         _self[:24], _tokc)
                            _args["client"] = _tokc
                            # T-251 补：memory_write 的署名参数叫 source，不是 client
                            _args["source"] = _tokc
                        elif not str(_args.get("client") or "").strip():
                            _args["client"] = _hint
                            log.info("mcp 客户端没自报名字，按浏览器标识记为 %s", _hint)
                        # 2026-12-06（T-252）：没有专属钥匙的端，自报的 client/source 也要
                        # 过一遍合法性检查，否则整段话会被当成端名写进库。
                        for _k in ("client", "source"):
                            _v = str(_args.get(_k) or "").strip()
                            if _v:
                                _cv = _clean_source(_v, "")
                                if _cv != _v:
                                    # 2026-12-12 注：这里的 _who 要到下面才赋值，走到这一支
                                    # 会抛 NameError（被外层 except 吞掉，只少一行日志）。原样保留。
                                    log.info("mcp 参数 %s 不合格，改记为 %s", _k, _cv or _who)
                                    _args[_k] = _cv or _who
            # 2026-12-06（T-244）：不论调的是哪个工具，都留一行「谁调了什么」。
            # 原来只有 memory_recall 写 recall_trace，客户端改用 memory_search /
            # memory_get 时，页面上完全看不见它在用库（21:15 那次就是这样）。
            _ua = (request.headers.get("user-agent") or "-")[:60]
            _who = (_tokc or _hint or _alias(request.headers.get("x-mnemo-client") or "")
                    or client_of(request))
            for _it in (payload if isinstance(payload, list) else [payload]):
                if not isinstance(_it, dict):
                    continue
                _m = _it.get("method")
                if _m == "tools/call":
                    _nm = str((_it.get("params") or {}).get("name") or "?")
                    log.info("mcp-tool name=%s client=%s ua=%r", _nm, _who, _ua)
                elif _m in ("initialize", "tools/list"):
                    log.info("mcp-handshake method=%s client=%s ua=%r", _m, _who, _ua)
        except Exception:
            log.exception("mcp 端名兜底失败（不影响请求本身）")
        resp = handle_rpc(st, payload)
        headers = {"Mcp-Session-Id": request.headers.get("mcp-session-id") or "mnemo-stdio"}
        if resp is None:
            return JSONResponse({}, status_code=202, headers=headers)
        return JSONResponse(resp, headers=headers)

    @app.get("/mcp")
    def mcp_get(request: Request) -> JSONResponse:
        """Streamable HTTP 规范里 GET 是"服务端主动推送流"的可选能力。

        mnemo 不提供服务端推送，因此对想要 SSE 流的客户端直接回 405，
        客户端会退回到纯 POST 模式；浏览器直接访问仍能看到端点说明。
        """
        if "text/event-stream" in (request.headers.get("accept") or ""):
            return JSONResponse(
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32000, "message": "GET stream not supported"}},
                status_code=405,
                headers={"Allow": "POST"},
            )
        return JSONResponse({"transport": "streamable-http", "protocolVersion": "2025-06-18",
                             "tools": [t["name"] for t in TOOLS],
                             "hint": "POST JSON-RPC 到本端点；或使用 stdio: python -m mnemo.cli mcp"})
