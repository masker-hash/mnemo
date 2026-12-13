# -*- coding: utf-8 -*-
"""老记忆的 alias 回填回归（scripts/backfill_alias.py）。

三条断言：
1. 只报告模式不写库（--apply 不加时 mem_alias 行数不动）。
2. 有「问法：…」声明的记忆能被补出 alias 行；没有声明的记忆不产生行。
3. 重复跑幂等：同一 mid 的行数不翻倍。
"""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from mnemo import db as dbmod                 # noqa: E402
import backfill_alias as bf                   # noqa: E402


def _db():
    tmp = tempfile.mkdtemp(prefix="mnemo-alias-")
    d = dbmod.Database(Path(tmp) / "t.db")
    return d


def _mem(db, mid, content):
    db.execute(
        "INSERT INTO memory(id, content, content_norm, content_hash, state, created_at,"
        " updated_at, stored_at) VALUES(?,?,?,?,?,?,?,?)",
        (mid, content, content, "h-" + mid, "active",
         "2026-12-14T00:00:00Z", "2026-12-14T00:00:00Z", "2026-12-14T00:00:00Z"))
    db.commit()


def _rows(db):
    return db.q("SELECT mid, phrase FROM mem_alias")


def main() -> int:
    res = []
    d = _db()
    _mem(d, "m1", "问法（怎么问都答这条）：我多大、我今年几岁\n其余正文。")
    _mem(d, "m2", "一条没有声明的普通记忆")
    r0 = bf.run(d, apply=False)
    ok = r0["with_phrases"] == 1 and len(_rows(d)) == 0
    print("%s 只报告不写库" % ("PASS" if ok else "FAIL"))
    res.append(ok)

    r1 = bf.run(d, apply=True)
    rows = _rows(d)
    ok = r1["mids"] == 1 and {r["mid"] for r in rows} == {"m1"} and len(rows) >= 2
    print("%s 有声明的补出 alias、无声明的没有" % ("PASS" if ok else "FAIL"))
    res.append(ok)

    n1 = len(rows)
    bf.run(d, apply=True)
    ok = len(_rows(d)) == n1
    print("%s 重复跑幂等" % ("PASS" if ok else "FAIL"))
    res.append(ok)

    print("\n%d/%d 通过" % (sum(res), len(res)))
    return 0 if all(res) else 1


if __name__ == "__main__":
    raise SystemExit(main())
