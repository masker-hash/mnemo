"""策略键审计：谁在读、谁没登记、谁是真死键。

用法：
    runtime\\python.exe scripts\\ops\\policy_audit.py data\\mnemo.db
    python scripts/ops/policy_audit.py data/mnemo.db --code-root ./mnemo

它回答三个问题（这是排障时最难答、也最容易答错的三个）：

1. **真死键**：线上 policy 表里有、但源码里 0 次出现 —— 可以直接清。
2. **未登记键**：代码 `policy.get("x", 默认)` 在读，但默认表里没有 ——
   打分照旧跑，`PUT /v1/policy/x` 却回 400。这种比死键更隐蔽：功能"看着正常"，
   开关"调不动"。0.6.26 补过 13 个，以后新加键要接着守（`scripts/test_policy_registered.py`）。
3. **间接读者**：`policy.get` 的键不是字面量（走 `_days(key)` / `cfg(key)` 传参），
   grep 会误判成死键，这里用"源码是否原样出现该串"把它们分出来。

口径说明：判断"直接读者"用 ast，不用正则 —— 正则会把注释里的键名当读者，
也会漏掉 `policy["x"]` 这种写法。
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import sqlite3
import sys


def scan_readers(root: str) -> dict:
    out: dict[str, list] = {}

    def walk_file(path: str) -> None:
        try:
            with open(path, encoding="utf-8") as fh:
                tree = ast.parse(fh.read())
        except (SyntaxError, UnicodeDecodeError):
            return
        stack: list[str] = []

        class V(ast.NodeVisitor):
            def visit_FunctionDef(self, node):
                stack.append(node.name)
                self.generic_visit(node)
                stack.pop()

            visit_AsyncFunctionDef = visit_FunctionDef

            def _rec(self, key, lineno):
                if isinstance(key, str) and key:
                    out.setdefault(key, []).append(
                        "%s:%s:%d" % (os.path.basename(path),
                                      ".".join(stack) or "<module>", lineno))

            def visit_Call(self, node):
                f = node.func
                if isinstance(f, ast.Attribute) and f.attr == "get":
                    base = f.value
                    nm = base.id if isinstance(base, ast.Name) else getattr(base, "attr", "")
                    if nm in ("policy", "pol", "p") and node.args:
                        a = node.args[0]
                        if isinstance(a, ast.Constant):
                            self._rec(a.value, node.lineno)
                self.generic_visit(node)

            def visit_Subscript(self, node):
                base = node.value
                nm = base.id if isinstance(base, ast.Name) else getattr(base, "attr", "")
                if nm in ("policy", "pol", "p") and isinstance(node.slice, ast.Constant):
                    self._rec(node.slice.value, node.lineno)
                self.generic_visit(node)

        V().visit(tree)

    for dirpath, _d, files in os.walk(root):
        if "bench_site" in dirpath:
            continue
        for fn in files:
            if fn.endswith(".py"):
                walk_file(os.path.join(dirpath, fn))
    return out


def read_source(root: str) -> str:
    blob = []
    for dirpath, _d, files in os.walk(root):
        if "bench_site" in dirpath:
            continue
        for fn in files:
            if fn.endswith(".py"):
                try:
                    with open(os.path.join(dirpath, fn), encoding="utf-8") as fh:
                        blob.append(fh.read())
                except UnicodeDecodeError:
                    pass
    return "\n".join(blob)


def live_policy(db_path: str) -> dict:
    """直接从库里读 policy 表（不启服务，避免锁）。"""
    con = sqlite3.connect(db_path)
    con.execute("PRAGMA query_only=1")
    rows = con.execute("SELECT key, value FROM policy").fetchall()
    con.close()
    return {k: v for k, v in rows}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("db")
    ap.add_argument("--code-root", default=None,
                    help="代码目录，默认是本脚本所在仓库的 mnemo/")
    ap.add_argument("--json", default=None, help="把结果另存一份 JSON")
    args = ap.parse_args()

    root = args.code_root or os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "mnemo")
    if not os.path.isdir(root):
        print("找不到代码目录：%s（用 --code-root 指定）" % root)
        return 2

    readers = scan_readers(root)
    src = read_source(root)
    live = live_policy(args.db)
    live_keys = set(live)

    dead = sorted(k for k in live_keys if k not in readers)
    true_dead = [k for k in dead if k not in src]
    indirect = [k for k in dead if k in src]
    # 这几个是从普通 dict 上 get 出来的，命中是误报，明确剔掉
    FAKE = {"content", "meta", "scope", "title", "id", "ts", "kind", "state"}
    unreg = sorted(k for k in readers if k not in live_keys and k not in FAKE)

    # 2026-12-13（0.6.45）：第四组——空转键。
    # 病根：`channel_gate` / `owner_in_important` / `owner_in_recent` 三个键"关着"，
    # 但即使打开也没效果，因为它们管的通道在 channel_weights 里权重是 0。
    # 这类键不算死键（代码确实在读），但它是台账里的"假旋钮"：调它的人会以为在改行为。
    weights = {}
    try:
        raw = live.get("channel_weights") or "{}"
        weights = json.loads(raw) if isinstance(raw, str) else dict(raw)
    except Exception:
        weights = {}
    CHANNEL_HOME = {
        "channel_gate": ("recent", "important"),
        "owner_in_important": ("important",),
        "owner_in_recent": ("recent",),
    }
    idling = []
    for key, chans in CHANNEL_HOME.items():
        if key not in live_keys:
            continue
        w = [float(weights.get(c, 0) or 0) for c in chans]
        if max(w, default=0) <= 0:
            idling.append((key, chans, live.get(key)))

    print("policy 表 %d 键 / 代码直接读者 %d 个 / 交集 %d"
          % (len(live_keys), len(readers), len(live_keys & set(readers))))

    print("\n=== 1. 真死键（线上有、源码 0 次出现，可直接清）：%d 个 ===" % len(true_dead))
    for k in true_dead:
        print("  %-34s = %s" % (k, str(live[k])[:36]))
    if not true_dead:
        print("  （无）")

    print("\n=== 2. 未登记键（代码在读、默认表里没有，PUT 会 400）：%d 个 ===" % len(unreg))
    for k in unreg:
        print("  %-34s %s" % (k, readers[k][0]))
    if not unreg:
        print("  （无）")

    print("\n=== 3. 间接读者（grep 会误判成死键）：%d 个 ===" % len(indirect))
    for k in indirect:
        print("  %-34s 源码出现 %d 次" % (k, src.count(k)))
    if not indirect:
        print("  （无）")

    print("\n=== 4. 空转键（键关着、且它管的通道权重为 0 —— 打开也不会有变化）：%d 个 ===" % len(idling))
    for k, chans, val in idling:
        print("  %-24s = %-8s 依赖通道 %s（权重 0）" % (k, str(val), "/".join(chans)))
    if not idling:
        print("  （无）")

    print("\n结论怎么用：")
    print("  · 第 1 组可以清（但删键要人点头），清完跑 test_policy_registered.py 确认没误伤")
    print("  · 第 2 组要么补进 store._init_policy，要么在 docs 里写明“只能用默认值”")
    print("  · 第 3 组不要删，它们是真的在用")
    print("  · 第 4 组不用删，但文档里要标“空转”：调它不改变行为（先把通道权重抬起来再谈）")

    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump({"true_dead": true_dead, "unregistered": unreg,
                       "indirect": {k: src.count(k) for k in indirect},
                       "idling": [{"key": k, "channels": list(c), "value": v}
                                  for k, c, v in idling]},
                      fh, ensure_ascii=False, indent=2)
        print("\n已写出 %s" % args.json)
    return 0


if __name__ == "__main__":
    sys.exit(main())
