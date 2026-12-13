# -*- coding: utf-8 -*-
"""运维日志保留期清理（prune_admin_logs）的回归测试。

背景（2026-12-13，0.6.49）：`state_seen`（已见去重缓存，15.5 万行 / 13 MB）从线上库
DROP 之后，清理函数里还留着它，每轮 gc 都会多打一行 `skipped (no such table)`，
等于把已删的东西当活物供着。这刀把清单收成 oplog / state_audit 两张。

这里守住三件事：
1. 清单里不再有 state_seen；
2. oplog 超过保留期的行会被导出到 _archive 并从库里删掉；
3. 表不存在时不抛错（老库/新库都能跑）。

跑法：python scripts/test_prune_logs.py
"""
import shutil
import sys
import tempfile
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mnemo import db as dbmod          # noqa: E402
from mnemo import forgetting as fg     # noqa: E402


def main() -> int:
    res = []
    tmp = tempfile.mkdtemp(prefix="mnemo_prunelog_")
    d = dbmod.Database(Path(tmp) / "t.db")
    now = datetime(2026, 12, 13, tzinfo=timezone.utc)
    try:
        d.execute("INSERT INTO oplog(ts, actor, op, target, detail) VALUES(?,?,?,?,?)",
                  ((now - timedelta(days=45)).strftime("%Y-%m-%dT%H:%M:%SZ"), "t", "write", "m1", "{}"))
        d.execute("INSERT INTO oplog(ts, actor, op, target, detail) VALUES(?,?,?,?,?)",
                  (now.strftime("%Y-%m-%dT%H:%M:%SZ"), "t", "write", "m2", "{}"))
        d.commit()

        n = fg.prune_admin_logs(d, {}, now, arch_dir=str(Path(tmp) / "_archive"))
        left = {r["target"] for r in d.q("SELECT target FROM oplog")}
        arch = list((Path(tmp) / "_archive").glob("prune-oplog-*.jsonl"))

        src = Path(fg.__file__).read_text(encoding="utf-8")
        ok1 = '"state_seen": _days(' not in src
        print("%s 清理清单只剩 oplog / state_audit（days_map 里不再有 state_seen）"
              % ("PASS" if ok1 else "FAIL"))
        res.append(ok1)

        # 新库初始化会自己写 20 条 oplog migrate 记录（每个 schema 步骤一条），所以只按目标判断
        ok2 = n == 1 and "m1" not in left and "m2" in left
        print("%s 45 天前那条被清、今天那条留着（删 %d 行）" % ("PASS" if ok2 else "FAIL", n))
        res.append(ok2)

        ok3 = len(arch) == 1
        print("%s 删之前先导出到 _archive（%d 个文件）" % ("PASS" if ok3 else "FAIL", len(arch)))
        res.append(ok3)

        # 表不在时也不许抛：新库 schema 根本没有 state_seen
        no_tbl = d.q1("SELECT name FROM sqlite_master WHERE type='table' AND name='state_seen'")
        ok4 = no_tbl is None
        print("%s 新库里没有 state_seen 表，清理照常跑完" % ("PASS" if ok4 else "FAIL"))
        res.append(ok4)
    finally:
        try:
            d.close()
        except Exception:
            pass
        shutil.rmtree(tmp, ignore_errors=True)

    print("\n合计 %d/%d 通过" % (sum(res), len(res)))
    return 0 if all(res) else 1


if __name__ == "__main__":
    raise SystemExit(main())
