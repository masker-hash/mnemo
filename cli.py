"""命令行入口：既能当服务端（serve / mcp），也能当跨平台客户端（--remote）。

客户端模式故意只用标准库 urllib，这样在手机 Termux、Windows、macOS、甚至
QNAP 自带 python 上都能直接跑，不用装任何依赖 —— "跨平台使用"的兜底路径。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

from .config import Settings


def _remote(args, method: str, path: str, body: dict | None = None):
    url = args.remote.rstrip("/") + path
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    token = args.token or os.getenv("MNEMO_TOKEN", "")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read().decode("utf-8")
            try:
                return json.loads(raw)
            except json.JSONDecodeError:
                return raw
    except urllib.error.HTTPError as exc:
        return {"error": exc.code, "body": exc.read().decode("utf-8", "ignore")}
    except urllib.error.URLError as exc:
        return {"error": "unreachable", "detail": str(exc)}


def _print(obj) -> None:
    if isinstance(obj, (dict, list)):
        print(json.dumps(obj, ensure_ascii=False, indent=2))
    else:
        print(obj)


def _store(args):
    from .store import MemoryStore

    return MemoryStore(Settings.from_env())


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="mnemo", description="自托管长期记忆库（NAS 单机版）")
    p.add_argument("--remote", default="", help="远程模式：http://nas:7788")
    p.add_argument("--token", default="", help="远程模式的 Bearer Token（默认读 MNEMO_TOKEN）")
    sub = p.add_subparsers(dest="cmd", required=True)

    serve = sub.add_parser("serve", help="启动 HTTP 服务（REST + MCP）")
    serve.add_argument("--host", default=os.getenv("MNEMO_HOST", "0.0.0.0"))
    serve.add_argument("--port", type=int, default=int(os.getenv("MNEMO_PORT", "7788")))

    sub.add_parser("mcp", help="以 stdio 方式提供 MCP（给 Claude Desktop / Cursor 拉起）")
    sub.add_parser("warmup", help="启动自检：补嵌入、重建向量索引、跑一次遗忘预演")
    sub.add_parser("stats", help="库状态")

    w = sub.add_parser("write", help="写入记忆")
    w.add_argument("content")
    w.add_argument("--kind")
    w.add_argument("--scope", default="default")
    w.add_argument("--source", default="cli")
    w.add_argument("--tags", default="")
    w.add_argument("--importance", type=float)
    w.add_argument("--pinned", action="store_true")

    s = sub.add_parser("search", help="混合检索")
    s.add_argument("query")
    s.add_argument("-k", type=int, default=8)
    s.add_argument("--scope")
    s.add_argument("--mode", default="hybrid", choices=["hybrid", "vector", "keyword"])
    s.add_argument("--include-archived", action="store_true")

    g = sub.add_parser("get", help="取一条记忆")
    g.add_argument("id")

    l = sub.add_parser("list", help="列出记忆")
    l.add_argument("--scope")
    l.add_argument("--kind")
    l.add_argument("--state", default="active")
    l.add_argument("--limit", type=int, default=30)

    a = sub.add_parser("associate", help="联想扩散")
    a.add_argument("id")
    a.add_argument("--hops", type=int, default=1)
    a.add_argument("--limit", type=int, default=20)

    f = sub.add_parser("feedback", help="反馈有用/无用")
    f.add_argument("id")
    f.add_argument("--verdict", default="useful", choices=["useful", "useless"])

    gc = sub.add_parser("gc", help="自动遗忘分级")
    gc.add_argument("--apply", action="store_true", help="不加该参数则为预演")

    sub.add_parser("grow", help="自我升级（巩固/冲突/晋升/策略自调）")
    sub.add_parser("backfill", help="补齐向量并重建向量索引")
    sub.add_parser("reindex", help="重建向量索引")

    ex = sub.add_parser("export", help="导出 NDJSON")
    ex.add_argument("path")

    im = sub.add_parser("import", help="导入 NDJSON")
    im.add_argument("path")

    mg = sub.add_parser("migrate-mnemon", help="从 dsh-mnemon 迁移")
    mg.add_argument("path", help="Mnemon 根目录（含 data/ 与 documents/）")
    mg.add_argument("--map", default="", help="scope 映射 JSON 文件")
    mg.add_argument("--no-docs", action="store_true")
    mg.add_argument("--dry-run", action="store_true")

    mgd = sub.add_parser("migrate-docs", help="仅迁移 Mnemon documents/ 下的 md 文档")
    mgd.add_argument("path", help="Mnemon 根目录（含 documents/）")

    pol = sub.add_parser("policy", help="查看或修改策略参数")
    pol.add_argument("--set", nargs=2, metavar=("KEY", "JSON_VALUE"))

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.cmd == "serve":
        import uvicorn

        from .api import create_app

        settings = Settings.from_env()
        uvicorn.run(create_app(settings), host=args.host, port=args.port)
        return 0

    if args.cmd == "mcp":
        from .mcp_server import serve_stdio

        serve_stdio(_store(args))
        return 0

    if args.remote:
        if args.cmd == "write":
            return _print(_remote(args, "POST", "/v1/memories", {
                "content": args.content, "kind": args.kind, "scope": args.scope,
                "source": args.source, "importance": args.importance, "pinned": args.pinned,
                "tags": [t for t in args.tags.split(",") if t],
            })) or 0
        if args.cmd == "search":
            return _print(_remote(args, "POST", "/v1/search", {
                "query": args.query, "k": args.k, "scope": args.scope, "mode": args.mode,
                "include_archived": args.include_archived,
            })) or 0
        if args.cmd == "get":
            return _print(_remote(args, "GET", f"/v1/memories/{args.id}")) or 0
        if args.cmd == "list":
            return _print(_remote(args, "GET", f"/v1/memories?limit={args.limit}&state={args.state}")) or 0
        if args.cmd == "associate":
            return _print(_remote(args, "POST", f"/v1/associate?id={args.id}&hops={args.hops}&limit={args.limit}")) or 0
        if args.cmd == "feedback":
            return _print(_remote(args, "POST", "/v1/feedback", {"id": args.id, "verdict": args.verdict})) or 0
        if args.cmd == "stats":
            return _print(_remote(args, "GET", "/v1/stats")) or 0
        if args.cmd == "grow":
            return _print(_remote(args, "POST", "/v1/grow")) or 0
        if args.cmd == "gc":
            return _print(_remote(args, "POST", f"/v1/gc?apply={'true' if args.apply else 'false'}")) or 0
        print(f"remote mode 不支持 {args.cmd}", file=sys.stderr)
        return 2

    store = _store(args)

    if args.cmd == "warmup":
        _print(store.warmup())
    elif args.cmd == "stats":
        _print(store.stats())
    elif args.cmd == "write":
        _print(store.remember(args.content, kind=args.kind, scope=args.scope, source=args.source,
                              tags=[t for t in args.tags.split(",") if t], importance=args.importance,
                              pinned=args.pinned))
    elif args.cmd == "search":
        _print(store.search(args.query, k=args.k, scope=args.scope, mode=args.mode,
                            include_archived=args.include_archived))
    elif args.cmd == "get":
        _print(store.get(args.id))
    elif args.cmd == "list":
        _print(store.list_memories(scope=args.scope, kind=args.kind, state=args.state, limit=args.limit))
    elif args.cmd == "associate":
        _print(store.associate(args.id, hops=args.hops, limit=args.limit))
    elif args.cmd == "feedback":
        _print(store.feedback(args.id, args.verdict))
    elif args.cmd == "gc":
        _print(store.gc(apply=args.apply))
    elif args.cmd == "grow":
        _print(store.grow(reason="cli"))
    elif args.cmd == "backfill":
        n = store.backfill_embeddings()
        rows = store.db.vec_rebuild() if store.db.vec_ready else 0
        _print({"embedded": n, "vector_rows": rows})
    elif args.cmd == "reindex":
        _print({"vector_rows": store.db.vec_rebuild() if store.db.vec_ready else 0})
    elif args.cmd == "export":
        _print(store.export_jsonl(args.path))
    elif args.cmd == "import":
        _print(store.import_jsonl(args.path))
    elif args.cmd == "migrate-mnemon":
        from .importer import import_mnemon

        scope_map = {}
        if args.map and os.path.exists(args.map):
            with open(args.map, encoding="utf-8") as fh:
                scope_map = json.load(fh)
        _print(import_mnemon(store, args.path, scope_map=scope_map,
                             include_docs=not args.no_docs, dry_run=args.dry_run))
    elif args.cmd == "migrate-docs":
        from pathlib import Path

        from .importer import import_documents

        _print({"docs": import_documents(store, Path(args.path))})
    elif args.cmd == "policy":
        if args.set:
            store.db.set_policy(args.set[0], json.loads(args.set[1]), note="cli")
            _print(store.db.policy())
        else:
            _print(store.db.policy())
    store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
