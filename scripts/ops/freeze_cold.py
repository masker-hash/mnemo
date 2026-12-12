"""冷层（自动遗忘的第一步）：把"长期没人问过"的条从 active 挪到 cold。

默认**只试算不动手**（dry-run）。真动手要显式加 --apply。
为什么是 cold 不是删：用户明确说过"删表/迁库要我先点头"。cold 仍可查
（检索默认排除，显式 include_archived / state=cold 能取回），所以是可逆的一步。

判据（都可改，写在下面的常量里）：
  state='active' 且 last_access_at IS NULL（从未被召回）
  且 created_at 早于 --days 天（默认 90）
  且 默认只碰"外部资料"：scope GLOB 'ext:*' 或 kind IN ('doc','doc_chunk')

用法：
  python freeze_cold.py /data/mnemo.db                 # 试算
  python freeze_cold.py /data/mnemo.db --days 60       # 换阈值试算
  python freeze_cold.py /data/mnemo.db --apply         # 真转（会打印每一条）
"""
import argparse
import sqlite3
import sys
from datetime import datetime, timedelta, timezone

DAYS = 90
APPLY = False
ap = argparse.ArgumentParser()
ap.add_argument("db")
ap.add_argument("--days", type=int, default=DAYS)
ap.add_argument("--apply", action="store_true")
ap.add_argument("--all-scopes", action="store_true", help="连主人记忆一起算（慎用）")
ns = ap.parse_args()

con = sqlite3.connect(ns.db)
cutoff = (datetime.now(timezone.utc) - timedelta(days=ns.days)).strftime("%Y-%m-%dT%H:%M:%SZ")

where = ["state='active'", "last_access_at IS NULL", "created_at < ?"]
params = [cutoff]
if not ns.all_scopes:
    where.append("(scope GLOB 'ext:*' OR kind IN ('doc','doc_chunk'))")
sql_where = " AND ".join(where)

print("=== 判据 ===")
print("  " + sql_where.replace(" AND ", "\n  AND "))
print("  阈值 %d 天（更早于 %s）" % (ns.days, cutoff))

n = con.execute("SELECT COUNT(*) FROM memory WHERE " + sql_where, params).fetchone()[0]
print("\n候选 %d 条" % n)
if n:
    print("\n按 kind：")
    for k, c in con.execute("SELECT kind, COUNT(*) FROM memory WHERE " + sql_where +
                            " GROUP BY kind ORDER BY 2 DESC", params):
        print("  %-14s %6d" % (k, c))
    print("\n按 scope（前 8）：")
    for s, c in con.execute("SELECT scope, COUNT(*) FROM memory WHERE " + sql_where +
                            " GROUP BY scope ORDER BY 2 DESC LIMIT 8", params):
        print("  %-24s %6d" % (s, c))

if not ns.apply:
    print("\n（试算，未改动。真转请加 --apply）")
    sys.exit(0)

ids = [r[0] for r in con.execute("SELECT id FROM memory WHERE " + sql_where, params)]
print("\n=== 开始转 cold，共 %d 条 ===" % len(ids))
done = 0
for i in ids:
    con.execute("UPDATE memory SET state='cold', updated_at=? WHERE id=? AND state='active'",
                (datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), i))
    done += 1
con.commit()
print("已转 %d 条" % done)
print("转后 active = %d，cold = %d" % (
    con.execute("SELECT COUNT(*) FROM memory WHERE state='active'").fetchone()[0],
    con.execute("SELECT COUNT(*) FROM memory WHERE state='cold'").fetchone()[0]))
