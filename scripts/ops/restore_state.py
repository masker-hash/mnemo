"""从 state 快照还原 memory 的 state 列（撤掉冷层/归档实验）。

默认只试算，`--apply` 才真写。只改 state，不碰内容、不删行。

用法：
  python restore_state.py /data/mnemo.db /data/state-snapshot-20261213.csv            # 试算
  python restore_state.py /data/mnemo.db /data/state-snapshot-20261213.csv --apply    # 真还原
"""
import argparse
import csv
import sqlite3
from datetime import datetime, timezone

ap = argparse.ArgumentParser()
ap.add_argument("db")
ap.add_argument("snapshot")
ap.add_argument("--apply", action="store_true")
ns = ap.parse_args()

con = sqlite3.connect(ns.db)
snap = {}
with open(ns.snapshot, encoding="utf-8") as f:
    for row in csv.DictReader(f):
        snap[row["id"]] = row["state"]
print("快照里 %d 行" % len(snap))

diff = []
for i, cur in con.execute("SELECT id, state FROM memory"):
    want = snap.get(str(i))
    if want and want != cur:
        diff.append((i, cur, want))

print("与快照不一致 %d 行" % len(diff))
by_pair = {}
for _, cur, want in diff:
    by_pair[(cur, want)] = by_pair.get((cur, want), 0) + 1
for (cur, want), n in sorted(by_pair.items(), key=lambda x: -x[1]):
    print("  %-14s -> %-14s %6d 行" % (cur, want, n))

if not ns.apply:
    print("\n（试算，未改动。真还原请加 --apply）")
    raise SystemExit(0)

stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
n = 0
for i, _, want in diff:
    con.execute("UPDATE memory SET state=?, updated_at=? WHERE id=?", (want, stamp, i))
    n += 1
con.commit()
print("\n已还原 %d 行" % n)
print("现在：active=%d cold=%d" % (
    con.execute("SELECT COUNT(*) FROM memory WHERE state='active'").fetchone()[0],
    con.execute("SELECT COUNT(*) FROM memory WHERE state='cold'").fetchone()[0]))
