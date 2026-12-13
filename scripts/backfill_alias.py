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


_BAD_CHARS = "。！？：；（）【】〈〉《》\n\t…、“”‘’「」『』*()[]{}<>\"',、/\\|#&%$@+=_"
_ALLOW = set("？? -")


def _plausible(phrase: str) -> bool:
    """问法要像"一句能问出口的话"，不能是正文切片。

    线上第一次回填就踩到：`_declared_questions` 只要求「问法」后 14 字内有冒号，
    于是正文里"…这几条问法逐条调 score(phrase…"这种句子也被切出长串散文当问法
    （`等于这些条一律捞不到。补到 74 个（加 nas`、`**Q58 从…**`、`875 条问法逐条调 score(phrase`）。
    这类片段永远对不上用户的问句，但会占满 alias 通道的 hard 档（有分数下限）。

    所以回填另收一道白名单：只留 中文/字母/数字/空格/问号/短横线，
    长度 2~24。同一 mid 先删后插，带过滤重跑一次就能把上次灌进去的散文切片清掉。
    """
    s = (phrase or "").strip()
    if not (2 <= len(s) <= 24):
        return False
    for ch in s:
        if ch.isalnum() or ch in _ALLOW:
            continue
        return False
    return True


def run(db, apply: bool = False) -> dict:
    res = {"scanned": 0, "with_phrases": 0, "mids": 0, "phrases": 0, "apply": apply}
    rows = db.q("SELECT id, content FROM memory WHERE state!='deleted'")
    for r in rows:
        res["scanned"] += 1
        mid = str(r["id"] or "")
        phrases = [p for p in _declared_questions(str(r["content"] or "")) if _plausible(p)]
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
        try:
            db.commit()
        except Exception:
            pass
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
