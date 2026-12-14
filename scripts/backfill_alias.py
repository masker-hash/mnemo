"""把"自己声明的问法"补进 mem_alias（2026-12-14）。

背景：`write_ops.py` 里算 mid 的那行对 `sqlite3.Row` 用了 `.get("id")`，
每次写入都 AttributeError，被"老库没这张表"的兜底吞掉——**mem_alias 从此再没更新过**。
线上实测：2608 条 active 记忆里只有 100 条有 alias（875 行，多是更早版本留下的）。

写入路径已修好（新记忆会带 alias），但老记忆不会自己补。这个脚本扫一遍现有记
忆、按正文里的「问法：…」声明重建 alias 行：

  python scripts/backfill_alias.py            # 只报告，不写
  python scripts/backfill_alias.py --apply    # 真写

只动 `mem_alias`，不碰 fts、不碰正文；同一 mid 先删后插，所以重复跑是幂等的。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mnemo import db as dbmod          # noqa: E402
from mnemo.config import Settings      # noqa: E402
from mnemo.questions import _declared_questions  # noqa: E402


from mnemo.alias import plausible_phrase as _plausible   # 与写入路径共用一把尺子


def run(db, apply: bool = False) -> dict:
    res = {"scanned": 0, "with_phrases": 0, "mids": 0, "phrases": 0, "apply": apply}
    rows = db.q("SELECT id, content, title, state FROM memory WHERE state!='deleted'")
    for r in rows:
        res["scanned"] += 1
        mid = str(r["id"] or "")
        phrases = [p for p in _declared_questions(str(r["content"] or "")) if _plausible(p)]
        # 标题本身是最好的问法（写入路径同一条规矩），但只给活着的记忆加：
        # 归档/冷库的条目进 alias 只是白占 hard 档的位子，后面还要被 state 过滤掉。
        t = str(r["title"] or "").strip()
        if str(r["state"] or "") == "active" and t and _plausible(t) and t not in phrases:
            phrases.append(t)
            res["titles"] = res.get("titles", 0) + 1
        if not mid:
            continue
        if phrases:
            res["with_phrases"] += 1
            res["phrases"] += len(phrases)
        if not apply:
            continue
        try:
            # 先删后插：过滤后为空也要删。上一版没过滤时灌进去的散文切片
            # （`**Q58 从…**` 这类）正是靠这一步清掉的。
            db.execute("DELETE FROM mem_alias WHERE mid=?", (mid,))
            for ph in phrases:
                db.execute("INSERT OR IGNORE INTO mem_alias(mid, phrase) VALUES(?,?)", (mid, ph))
            if phrases:
                res["mids"] += 1
        except Exception as exc:  # noqa: BLE001
            print("skip %s: %s" % (mid, exc))
    if apply:
        # 扫描只覆盖活着的记忆。已删除/归档态的 mid 名下还压着上一版不过滤时灌进去的
        # 散文切片，它们永远不会被上面的循环碰到，所以最后统一扫一遍全表按尺子清掉。
        try:
            pruned = 0
            for row in db.q("SELECT mid, phrase FROM mem_alias"):
                if not _plausible(str(row["phrase"] or "")):
                    db.execute("DELETE FROM mem_alias WHERE mid=? AND phrase=?",
                               (row["mid"], row["phrase"]))
                    pruned += 1
            res["pruned"] = pruned
            db.commit()
        except Exception as exc:  # noqa: BLE001
            print("prune failed: %s" % exc)
    return res


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真写；不加就是只看")
    ap.add_argument("--db", default="")
    a = ap.parse_args(argv)
    path = a.db or Settings.from_env().db_path
    db = dbmod.Database(Path(path))
    res = run(db, apply=a.apply)
    print("扫描 %(scanned)d 条，有声明问法 %(with_phrases)d 条，共 %(phrases)d 个问法" % res)
    if a.apply:
        print("已重建 %(mids)d 条 alias" % res)
    else:
        print("（只报告，没写。要写加 --apply）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

