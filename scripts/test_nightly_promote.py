# -*- coding: utf-8 -*-
"""T34/T36 交界的回归：日任务 nightly() 在 promote=True 时才会真写 memory。

背景（2026-12-12）：调度器里的日任务原来只产候选、落在 extract_candidate 等人晋升，
「自动」到影子表就断了。现在 nightly() 多一个 promote 开关，默认关；打开后
必须仍然过「本批语义去重」和「日配额」两道闸——这两道闸是实测「一晚 72 条、
一个月 +1700」之后才补的，日任务绝不能绕过它们。

跑法：python scripts/test_nightly_promote.py
"""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mnemo import db as dbmod        # noqa: E402
from mnemo import extract_v2 as m    # noqa: E402


class StubStore:
    s = None

    def __init__(self, db):
        self.db = db
        self.calls = []
        self._n = 0

    def remember(self, content, **kw):
        self.calls.append({"content": content, **kw})
        self._n += 1
        return {"id": "mem_%d" % self._n, "created": True}


def seed(db, n):
    for i in range(n):
        db.execute(
            "INSERT INTO extract_candidate(id,session_id,scope,client,text,kind,confidence,"
            "source_ids,quote,status,action,gate_json,similar_ids,created_at,decided_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("ecn%d" % i, "s1", "default", "",
             "第 %d 条完全不同的事实，用于验证日任务晋升闸门不失效。" % i,
             "fact", 0.8, "[]", "q-%d" % i, "pending", "ADD", "{}", "[]",
             "2026-12-12T00:00:%02dZ" % i, None))
    db.commit()
    return db.execute("SELECT COUNT(*) FROM extract_candidate").fetchone()


def main() -> int:
    res = []
    td = tempfile.mkdtemp()
    d = dbmod.Database(Path(td) / "n.db")
    try:
        n = seed(d, 3)
        res.append(("候选落表", n[0] == 3, n[0]))

        # ① 默认关：nightly 不 promote，库不变
        st = StubStore(d)
        out = m.nightly(st, sessions=0, cap=0, promote=False)
        res.append(("默认不写库", len(st.calls) == 0 and "promote" not in out, len(st.calls)))

        # ② 打开：日配额 2 时必须被夹住
        st = StubStore(d)
        m._recent_sessions = lambda *a, **k: []      # 不抽真实会话，只验晋升那一段
        out = m.nightly(st, sessions=0, cap=0, promote=True,
                        promote_limit=3, promote_daily_cap=2)
        pr = out.get("promote") or {}
        res.append(("日配额夹紧到 2", len(st.calls) == 2, (len(st.calls), pr.get("promoted"))))

        # ③ 幂等：同一批再跑一次，没有 pending 了就不写
        st2 = StubStore(d)
        out2 = m.nightly(st2, sessions=0, cap=0, promote=True,
                         promote_limit=3, promote_daily_cap=2)
        res.append(("再跑不重复写", len(st2.calls) == 0, len(st2.calls)))
    finally:
        d.conn.close()

    ok = 0
    for name, passed, detail in res:
        print(("PASS " if passed else "FAIL ") + name + "  " + str(detail))
        ok += 1 if passed else 0
    print("%d/%d 通过" % (ok, len(res)))
    return 0 if ok == len(res) else 1


if __name__ == "__main__":
    raise SystemExit(main())
