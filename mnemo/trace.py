"""T7 来源留痕：可追溯率怎么算，一条命令给出。

为什么要这个模块：项目里"记忆从哪来"一直是空的 —— 2026-12-11 只读量过，active
2936 条里 `quote` 非空 0 条、`source_ids` 非空 0 条。T8 想回填时发现没有原料，
只能改成前向采集。有了前向采集之后，判断"有没有在涨"必须有一条**可复算的查询**，
不能靠印象，所以把它固化成命令：

    python -m mnemo.trace            # 只看数
    python -m mnemo.trace --detail   # 再按 source 拆一下，看是哪条写入路径在传

口径（先说清楚，免得以后各算各的）：
- `active`：`memory.state='active' AND deleted_at IS NULL`，即她现在检索得到的那批。
- `quote 有值`：quote 列非空且去空白后 ≥ 8 字（短于此的不算能核对的原话）。
- `source_ids 可解析`：source_ids 里至少有一个 id 能在 `short_talk` 或 `short_archive`
  找到同一行 —— 能找到才算"顺着链走得到原文"，只有串没行不算。
- 历史 2936 条按定义永远是 unbacked，所以**整体比率会长期很低**；真正该看的是
  `backed_since` 之后新写的那批（默认取本次上线时间点，用 --since 传）。
"""
from __future__ import annotations

import json
import sys

ACTIVE_SQL = "m.state='active' AND m.deleted_at IS NULL"


def _counts(db, since: str = "") -> dict:
    where = ACTIVE_SQL + (" AND m.created_at >= ?" if since else "")
    args = (since,) if since else ()
    q = (
        "SELECT "
        " count(*) AS active,"
        " sum(CASE WHEN m.quote IS NOT NULL AND length(trim(m.quote))>=8 THEN 1 ELSE 0 END) AS quote_ok,"
        " sum(CASE WHEN m.source_ids IS NOT NULL AND m.source_ids<>'[]' THEN 1 ELSE 0 END) AS ids_ok,"
        " sum(CASE WHEN m.source_ids IS NOT NULL AND m.source_ids<>'[]' AND EXISTS ("
        "     SELECT 1 FROM json_each(m.source_ids) je"
        "     WHERE EXISTS (SELECT 1 FROM short_talk s WHERE s.id=CAST(je.value AS INTEGER))"
        "        OR EXISTS (SELECT 1 FROM short_archive a WHERE a.id=CAST(je.value AS INTEGER))"
        "   ) THEN 1 ELSE 0 END) AS ids_resolved"
        " FROM memory m WHERE " + where
    )
    row = dict(db.q1(q, args) or {})
    return {k: int(row.get(k) or 0) for k in ("active", "quote_ok", "ids_ok", "ids_resolved")}


def report(store, since: str = "", detail: bool = False) -> dict:
    db = store.db
    allc = _counts(db)
    newc = _counts(db, since) if since else {}
    out = {"since": since, "all": allc, "since_counts": newc}
    if detail:
        rows = db.q(
            "SELECT m.source AS source, count(*) AS n,"
            " sum(CASE WHEN m.quote IS NOT NULL AND length(trim(m.quote))>=8 THEN 1 ELSE 0 END) AS quote_ok,"
            " sum(CASE WHEN m.source_ids IS NOT NULL AND m.source_ids<>'[]' THEN 1 ELSE 0 END) AS ids_ok"
            " FROM memory m WHERE " + ACTIVE_SQL +
            " GROUP BY m.source ORDER BY n DESC LIMIT 15")
        out["by_source"] = [dict(r) for r in rows]
    return out


def _pct(a: int, b: int) -> str:
    return "%.1f%%" % (100.0 * a / b) if b else "-"


def main() -> int:
    import argparse

    from . import store as store_mod

    ap = argparse.ArgumentParser()
    ap.add_argument("--since", default="", help="只看这个时间点之后写入的（ISO，如 2026-12-11T00:00:00Z）")
    ap.add_argument("--detail", action="store_true", help="按 source 拆开看")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    a = ap.parse_args()

    st = store_mod.MemoryStore(store_mod.Settings.from_env())
    rep = report(st, since=a.since, detail=a.detail)
    if a.json:
        print(json.dumps(rep, ensure_ascii=False, indent=1))
        return 0
    c = rep["all"]
    print("全库 active %d 条：quote 有值 %d（%s），source_ids 有值 %d（%s），可解析 %d（%s）"
          % (c["active"], c["quote_ok"], _pct(c["quote_ok"], c["active"]),
             c["ids_ok"], _pct(c["ids_ok"], c["active"]),
             c["ids_resolved"], _pct(c["ids_resolved"], c["active"])))
    if a.since:
        n = rep["since_counts"]
        print("%s 之后写入 %d 条：quote %d（%s），source_ids %d（%s），可解析 %d（%s）"
              % (a.since, n["active"], n["quote_ok"], _pct(n["quote_ok"], n["active"]),
                 n["ids_ok"], _pct(n["ids_ok"], n["active"]),
                 n["ids_resolved"], _pct(n["ids_resolved"], n["active"])))
    for r in rep.get("by_source") or []:
        print("  %-18s n=%-5d quote=%-5d ids=%d" % (
            str(r["source"])[:18], r["n"], r["quote_ok"], r["ids_ok"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
