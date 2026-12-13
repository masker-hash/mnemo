"""写入基准用例（golden）：给"改写入路径"造一个同输入同输出的对拍手段。

背景：`remember()` 375 行、写入合并跨 4 层，评估想拆它。没有对拍手段时拆它=拿线上数据赌。
这个脚本用一个**全新空库**跑固定的一串写入（覆盖精确去重 / 近似合并 / 问句闸 / 脱敏 /
封档标签 / link / dedupe=False / defer_commit / owner 画像 / 长文），再把"库的关键状态"
归一化后 dump 成 JSON。同一份代码跑两次应当**逐字节相同**；改代码后再跑一次比对。

用法：
  python scripts/ops/golden_write.py --out golden.json     # 生成
  python scripts/ops/golden_write.py --check golden.json   # 比对（不一致 → 退出码 1）

环境：需要 MNEMO_MODEL_DIR 指向本地模型目录（向量要真算，近似合并才走得到）。
基线是在 bge-small-zh-v1.5-int8 上生成的；换模型后必须重新 --out，否则阈值边界会抖。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from pathlib import Path

# 让 `python scripts/ops/golden_write.py`（cwd=解压目录或 repo 根）能找到 mnemo 包
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


CASES = [
    # (名字, kwargs)
    ("plain", dict(content="NAS 的内网地址是 nas-keeper.local，记忆库容器端口 7788。",
                   kind="fact", scope="default", title="NAS 地址")),
    ("exact-dup", dict(content="NAS 的内网地址是 nas-keeper.local，记忆库容器端口 7788。",
                       kind="fact", scope="default", title="NAS 地址")),
    ("near-dup", dict(content="NAS 的内网地址是 nas-keeper.local，记忆库容器端口是 7788。",
                      kind="fact", scope="default", title="NAS 地址（重复说法）")),
    # 问句闸（0a2）只拦特定模式，这条是"普通问句"，当前放行——基准记录的是现状，
    # 不是"应该拦"。谁改了闸，这里会立刻变红。
    ("question-shape", dict(content="你知道吗，记忆库的端口是多少？", kind="fact")),
    ("redact", dict(content="家里路由器的密码是 占位口令不写真值", kind="fact", title="路由器口令")),
    ("sealed-tag", dict(content="这段是封档测试：只允许主人看的一段话。",
                        kind="note", scope="owner", tags=["vis:sealed"])),
    ("owner-identity", dict(content="主人的常用编辑器是 VS Code。",
                            kind="identity", scope="owner", importance=0.9)),
    ("no-dedupe", dict(content="NAS 的内网地址是 nas-keeper.local，记忆库容器端口 7788。",
                       kind="fact", dedupe=False, title="强制副本")),
    ("with-quote", dict(content="实验室那台机器跑的是 J3455，热得厉害。",
                        kind="fact", quote="2026-12-13 现场看到的：J3455 待机 55 度",
                        source_ids=[101, "line-7"])),
    ("long-doc", dict(content=("长文测试。" + "这一段用来把正文撑过一千五百字。" * 90)[:1600],
                      kind="doc", title="长文测试")),
    ("link-on", dict(content="记忆库跑在 NAS 上，端口和地址见上一条。",
                     kind="note", link=True)),
    ("defer", dict(content="延迟提交测试：这条应该在下一次 commit 时才落库。",
                   kind="note", defer_commit=True)),
]


def norm_id_map(rows):
    """把 mem_xxx 这类 id 换成 m1/m2…（按 rowid 顺序），避免随机 id 让对拍永远不等。"""
    m = {}
    for i, r in enumerate(rows, 1):
        m[r["id"]] = "m%d" % i
    return m


def scrub(text, ids):
    if not isinstance(text, str):
        return text
    for k, v in ids.items():
        text = text.replace(k, v)
    return text


def _jlist(raw):
    try:
        v = json.loads(raw) if raw else []
    except Exception:
        return []
    return v if isinstance(v, list) else []


def snapshot(st):
    rows = [dict(r) for r in st.db.q(
        "SELECT rowid, id, kind, scope, state, title, content_norm, tags, source, actor, "
        "importance, confidence, pinned, quote, source_ids, meta, retention "
        "FROM memory ORDER BY rowid")]
    ids = norm_id_map(rows)
    mem = []
    for r in rows:
        try:
            meta = json.loads(r["meta"]) if r["meta"] else {}
        except Exception:
            meta = {}
        if not isinstance(meta, dict):
            meta = {}
        for k in ("client_ip", "client_ua", "write_ms", "w_mark", "trace", "ts"):
            meta.pop(k, None)
        mem.append({
            "id": ids[r["id"]],
            "kind": r["kind"],
            "scope": r["scope"],
            "state": r["state"],
            "title": r["title"] or "",
            "content_norm": r["content_norm"],
            "tags": sorted(_jlist(r["tags"]) if isinstance(r["tags"], str) else (r["tags"] or [])),
            "source": r["source"],
            "actor": r["actor"] or "",
            "importance": round(float(r["importance"] or 0), 3),
            "confidence": round(float(r["confidence"] or 0), 3),
            "pinned": int(r["pinned"] or 0),
            "quote": r["quote"] or "",
            "source_ids": [scrub(str(x), ids) for x in _jlist(r["source_ids"])] if isinstance(r["source_ids"], str) else [],
            "meta": {k: scrub(v, ids) for k, v in sorted(meta.items())
                     if k in ("client", "redact", "intake", "kind")},
        })
    ops = [r["op"] for r in st.db.q("SELECT op FROM oplog ORDER BY id")]
    # 边只记关系类型与数量，不记端点：temporal（时间邻近）与 semantic（向量邻近）的
    # 端点依赖真实时钟与浮点序，同一份代码两次跑也会落到不同条目上（实测 m1 / m3 两种）。
    # 这里要量的是"写入路径有没有多建/少建边"，不是"边连到谁"。
    edges = {r["relation"]: int(r["n"]) for r in st.db.q(
        "SELECT relation, count(*) AS n FROM edge GROUP BY relation")}
    counts = {
        "memory": len(rows),
        "active": int(st.db.q1("SELECT count(*) AS n FROM memory WHERE state='active'")["n"]),
        "fts": int(st.db.q1("SELECT count(*) AS n FROM fts_content")["n"]),
        "vec": int(st.db.q1("SELECT count(*) AS n FROM vec_index_rowids")["n"]),
        "edge": sum(edges.values()),
        "oplog": len(ops),
    }
    return {"memory": mem, "oplog_ops": ops, "edges": edges, "counts": counts}


def run():
    tmp = tempfile.mkdtemp(prefix="mnemo-golden-")
    os.environ["MNEMO_DATA_DIR"] = tmp
    os.environ.setdefault("MNEMO_TOKEN", "t")
    os.environ.setdefault("MNEMO_PREWARM_DELAY", "9999")

    from mnemo.config import Settings
    from mnemo.store import MemoryStore

    st = MemoryStore(Settings.from_env())
    results = []
    ids = {}
    for name, kw in CASES:
        try:
            r = st.remember(**kw, trigger_grow=False)
            # 返回里的 id 也要归一：等全部跑完再统一替换
            results.append({"case": name, "ok": {k: r.get(k) for k in
                                                 ("action", "id", "reason", "merged_with", "kind", "scope")
                                                 if k in r}})
        except Exception as exc:
            results.append({"case": name, "error": type(exc).__name__ + ": " + str(exc)[:120]})

    snap = snapshot(st)
    # 用最终的 id→序号 把返回与 oplog 里的 id 也归一
    mapping = {}
    for i, r in enumerate(snap["memory"], 1):
        mapping["m%d" % i] = "m%d" % i
    # 从库里反向拿原始 id（snapshot 已替换，重新查一遍）
    raw_ids = {}
    for i, r in enumerate(st.db.q("SELECT rowid, id FROM memory ORDER BY rowid"), 1):
        raw_ids[r["id"]] = "m%d" % i
    for item in results:
        body = item.get("ok") or {}
        for k in ("id", "merged_with"):
            if isinstance(body.get(k), str):
                body[k] = raw_ids.get(body[k], body[k])
        item["ok"] = body
    snap["oplog_ops"] = [re.sub(r"mem_[0-9a-f]{16}", lambda m: raw_ids.get(m.group(0), m.group(0)), o)
                         for o in snap["oplog_ops"]]
    st.close()
    return {"cases": results, "state": snap}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out")
    ap.add_argument("--check")
    a = ap.parse_args()
    data = run()
    text = json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True)
    if a.out:
        Path(a.out).write_text(text, encoding="utf-8")
        print("写出 %s（%d 用例，memory %d 条）" % (a.out, len(data["cases"]), data["state"]["counts"]["memory"]))
        return 0
    if a.check:
        want = Path(a.check).read_text(encoding="utf-8")
        if want == text:
            print("OK 与基准逐字节一致")
            return 0
        import difflib
        diff = list(difflib.unified_diff(want.splitlines(), text.splitlines(), "基准", "本次", lineterm="", n=2))
        print("不一致，差异 %d 行：" % len(diff))
        for ln in diff[:40]:
            print(ln)
        return 1
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
