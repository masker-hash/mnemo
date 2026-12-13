# -*- coding: utf-8 -*-
"""重算 fts 的 questions 列（2026-12-13，0.6.60）。

**为什么需要**：`questions.build_questions` 只在写入/改库时跑一次，索引落进 fts 表。
改了拼装规则（比如这一版开始认「正文里自己声明的问法」、补了健康类口语词）之后，
**老条目不会自动跟上**——代码改了、库没变，症状是「明明改了却还是搜不到」。

**只动 questions 列，不动正文列**：正文列存的是归一化文本（去掉语气词、标点那套），
重算一遍要再跑一次 normalize，风险大于收益；直接从现有 fts 行里取回来复用。

用法（容器内）：
    python reindex_questions.py --db /data/mnemo.db                 # 全库
    python reindex_questions.py --db /data/mnemo.db --ids mem_a,mem_b   # 只重算几条
    python reindex_questions.py --db /data/mnemo.db --dry            # 只统计会变多少条

为什么默认全库：fts 是派生数据，重建是安全的（红线 3：派生数据可重建）。
但它会逐行写 fts，量大时占写锁——真要在线上跑，挑低峰，或先 --ids 验证。
"""
from __future__ import annotations

import argparse
import sqlite3
import sys


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="/data/mnemo.db")
    ap.add_argument("--ids", default="", help="逗号分隔的记忆 id；不给就全库")
    ap.add_argument("--dry", action="store_true", help="只统计，不写")
    ap.add_argument("--limit", type=int, default=0, help="最多处理多少条，0=不限")
    a = ap.parse_args()

    sys.path.insert(0, "/app")
    try:
        from mnemo.questions import build_questions, _declared_questions
    except Exception as exc:                       # noqa: BLE001
        print("导入 build_questions 失败：%s" % exc)
        return 2

    ids = [x.strip() for x in (a.ids or "").split(",") if x.strip()]
    conn = sqlite3.connect(a.db)
    conn.row_factory = sqlite3.Row
    if ids:
        marks = ",".join("?" * len(ids))
        rows = conn.execute(
            "SELECT rowid, id, title, content, tags, entities FROM memory WHERE id IN (%s)" % marks,
            ids,
        ).fetchall()
    else:
        sql = "SELECT rowid, id, title, content, tags, entities FROM memory"
        if a.limit:
            sql += " LIMIT %d" % int(a.limit)
        rows = conn.execute(sql).fetchall()

    changed = same = missing = 0
    alias_rows = 0
    for r in rows:
        # 2026-12-13（0.6.61）：顺带把 mem_alias 刷一遍——fts 那份给切词查，这份给
        # alias 通道拿原句直接比，两处必须同源（都来自 _declared_questions）。
        aliases = _declared_questions(r["content"] or "")
        if not a.dry:
            conn.execute("DELETE FROM mem_alias WHERE mid=?", (r["id"],))
            for ph in aliases:
                conn.execute("INSERT OR IGNORE INTO mem_alias(mid, phrase) VALUES(?,?)", (r["id"], ph))
        alias_rows += len(aliases)
        old = conn.execute("SELECT content, questions FROM fts WHERE rowid=?", (r["rowid"],)).fetchone()
        if not old:
            missing += 1
            continue
        qs = build_questions(r["title"] or "", r["content"] or "", r["tags"], r["entities"])
        if qs == (old["questions"] or ""):
            same += 1
            continue
        changed += 1
        if a.dry:
            continue
        conn.execute("DELETE FROM fts WHERE rowid=?", (r["rowid"],))
        conn.execute("INSERT INTO fts(rowid, content, questions) VALUES(?,?,?)",
                     (r["rowid"], old["content"], qs))
    if not a.dry and (changed or alias_rows):
        conn.commit()
    print("扫描 %d 条｜变更 %d｜未变 %d｜fts 里缺行 %d｜问法行 %d%s"
          % (len(rows), changed, same, missing, alias_rows, "（dry，未写入）" if a.dry else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
