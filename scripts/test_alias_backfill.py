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

    _mem(d, "m3", "问法：**Q58 从「完全查不到」升到第 8 名**、我身体有什么毛病？\n正文。")
    bf.run(d, apply=True)
    ph = [r["phrase"] for r in _rows(d) if r["mid"] == "m3"]
    ok = len(ph) == 1 and ph[0].startswith("我身体")
    print("%s 正文切片被过滤、真问句留下" % ("PASS" if ok else "FAIL"))
    res.append(ok)

    from mnemo.alias import plausible_phrase
    case_ok = (plausible_phrase("我身体有什么毛病？") and plausible_phrase("magpie 在哪改")
               and not plausible_phrase("**Q58 从…**") and not plausible_phrase("长" * 40)
               and not plausible_phrase("875 条问法逐条调 score(phrase"))
    print("%s plausible_phrase 边界" % ("PASS" if case_ok else "FAIL"))
    res.append(case_ok)

    # 死掉的记忆不参与扫描，它名下残留的脏行只能靠最后的全表 prune 清掉
    d.execute("INSERT INTO memory(id, content, content_norm, content_hash, state, created_at,"
              " updated_at, stored_at) VALUES(?,?,?,?,?,?,?,?)",
              ("m4", "已删除的旧记忆", "已删除的旧记忆", "h-m4", "deleted",
               "2026-12-14T00:00:00Z", "2026-12-14T00:00:00Z", "2026-12-14T00:00:00Z"))
    d.execute("INSERT INTO mem_alias(mid, phrase) VALUES('m4', '**Q58 从…**')")
    d.execute("INSERT INTO mem_alias(mid, phrase) VALUES('m4', '我旧的问法')")
    d.commit()
    r2 = bf.run(d, apply=True)
    ph = [r["phrase"] for r in _rows(d) if r["mid"] == "m4"]
    ok = ph == ["我旧的问法"] and r2.get("pruned") == 1
    print("%s 死记忆名下的脏行被全表 prune 清掉" % ("PASS" if ok else "FAIL"))
    res.append(ok)

    # 标题当问法：活记忆收，归档记忆的标题不收（进了也只会被 state 过滤掉）
    d.execute("INSERT INTO memory(id, title, content, content_norm, content_hash, state,"
              " created_at, updated_at, stored_at) VALUES(?,?,?,?,?,?,?,?,?)",
              ("m5", "路由器型号", "没有声明问法，只有标题", "x5", "h-m5", "active",
               "2026-12-14T00:00:00Z", "2026-12-14T00:00:00Z", "2026-12-14T00:00:00Z"))
    d.execute("INSERT INTO memory(id, title, content, content_norm, content_hash, state,"
              " created_at, updated_at, stored_at) VALUES(?,?,?,?,?,?,?,?,?)",
              ("m6", "旧笔记本内存条", "归档条目的标题不该进 alias", "x6", "h-m6", "archived",
               "2026-12-14T00:00:00Z", "2026-12-14T00:00:00Z", "2026-12-14T00:00:00Z"))
    d.commit()
    r3 = bf.run(d, apply=True)
    ok = ([r["phrase"] for r in _rows(d) if r["mid"] == "m5"] == ["路由器型号"]
          and [r["phrase"] for r in _rows(d) if r["mid"] == "m6"] == []
          and r3.get("titles", 0) == 1)
    print("%s 标题当问法：活记忆收、归档不收" % ("PASS" if ok else "FAIL"))
    res.append(ok)

    print("\n%d/%d 通过" % (sum(res), len(res)))
    return 0 if all(res) else 1


if __name__ == "__main__":
    raise SystemExit(main())
