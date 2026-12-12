"""导出 memory 的 (id,state) 快照，作为"冷层"实验的回滚依据。

用法：python dump_state.py /data/mnemo.db /data/state-snapshot-YYYYmmdd.csv
"""
import csv
import sqlite3
import sys
from datetime import datetime, timezone

con = sqlite3.connect(sys.argv[1])
out = sys.argv[2]
stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
with open(out, "w", newline="", encoding="utf-8") as f:
    w = csv.writer(f)
    w.writerow(["id", "state", "snapshot_at"])
    for i, s in con.execute("SELECT id, state FROM memory"):
        w.writerow([i, s, stamp])
n = con.execute("SELECT COUNT(*) FROM memory").fetchone()[0]
print("已导出 %d 行到 %s（快照时刻 %s）" % (n, out, stamp))
