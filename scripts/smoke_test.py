#!/usr/bin/env python3
"""冒烟测试：证明"装起来是活的"。

只用一个标准库，不装任何额外依赖。做五件事：
  1) GET  /health                服务活着
  2) POST /v1/memories           写一条（scope=test，免得污染真数据）
  3) POST /v1/search             能按原话找回它，且排第 1
  4) GET  /v1/memories/{id}      按 id 读回来
  5) DELETE /v1/memories/{id}    软删掉

用法：
    python scripts/smoke_test.py --base http://127.0.0.1:7788 --token <MNEMO_TOKEN>
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request


def fix_console_encoding() -> None:
    """英文 Windows 的 stdout 是 cp1252，本脚本要打印服务端返回体（含中文），
    不加兜底会 UnicodeEncodeError 直接退出——看起来像"冒烟失败"，其实服务是好的。
    详见 scripts/run_local.py 里同名函数的注释（不共用模块的原因也在那儿）。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except (AttributeError, ValueError):
            pass


def call(base: str, token: str, method: str, path: str, body: dict | None = None):
    url = base.rstrip("/") + path
    data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    req.add_header("Authorization", "Bearer " + token)
    req.add_header("x-mnemo-client", "smoke-test")
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        return e.code, {"error": e.read()[:300].decode("utf-8", "replace")}


def check(name: str, ok: bool, extra: str = "") -> bool:
    print(f"[{'OK ' if ok else 'FAIL'}] {name} {extra}")
    return ok


def main() -> int:
    fix_console_encoding()
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:7788")
    ap.add_argument("--token", default="")
    a = ap.parse_args()

    all_ok = True
    st, body = call(a.base, a.token, "GET", "/health")
    all_ok &= check("health", st == 200, f"status={st} body={json.dumps(body, ensure_ascii=False)[:160]}")

    marker = f"冒烟测试 {int(time.time())}"
    content = f"{marker}：mnemo 部署成功。这条由 scripts/smoke_test.py 写入，测完会软删。"
    st, body = call(a.base, a.token, "POST", "/v1/memories", {
        "title": "smoke-test",
        "content": content,
        "kind": "note",
        "scope": "test",
        "tags": ["smoke"],
    })
    mid = body.get("id") or (body.get("memory") or {}).get("id")
    all_ok &= check("write", st in (200, 201) and bool(mid), f"status={st} id={mid}")

    if mid:
        st, body = call(a.base, a.token, "POST", "/v1/search", {"query": marker, "k": 5})
        ids = [x.get("id") for x in (body.get("results") or [])]
        all_ok &= check("search", st == 200 and ids[:1] == [mid], f"status={st} top3={ids[:3]}")

        st, body = call(a.base, a.token, "GET", f"/v1/memories/{mid}")
        all_ok &= check("read", st == 200, f"status={st}")

        st, body = call(a.base, a.token, "DELETE", f"/v1/memories/{mid}")
        all_ok &= check("delete", st in (200, 204), f"status={st}")

    print("\n结论：" + ("全部通过" if all_ok else "有失败项，看上面哪一行"))
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
