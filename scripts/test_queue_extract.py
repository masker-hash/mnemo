# -*- coding: utf-8 -*-
"""第31层「白板写入即入队 + 队列消费」的回归测试。

不调模型：run_shadow 换成假的，只验队列行为本身——
入队幂等、静默窗没过不动手、到点按水位增量抽、抽完删行、追平/太短会话直接清掉、
连败 5 次丢弃。真链路（写白板 → 几十秒后候选出现）留到本地服冒烟。

跑法：python scripts/test_queue_extract.py
"""
import shutil
import sys
import tempfile
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mnemo import db as dbmod        # noqa: E402
from mnemo import extract_v2 as m    # noqa: E402


OLD = "2026-01-01T00:00:00Z"   # 足够旧，一定越过静默窗


def seed(db, sid, n):
    for i in range(n):
        db.execute(
            "INSERT INTO short_talk(session_id,role,content,ts,expire_at) VALUES(?,?,?,?,?)",
            (sid, "user" if i % 2 == 0 else "assistant", "第%d轮" % i,
             "2026-12-12T10:%02d:00Z" % (i % 60), "2027-01-01T00:00:00Z"))
    db.commit()


def qrows(db):
    return {r["session_id"]: dict(r) for r in db.q("SELECT * FROM extract_queue")}


def main() -> int:
    res = []
    tmp = tempfile.mkdtemp(prefix="mnemo_queue_")
    d = dbmod.Database(Path(tmp) / "t.db")
    st = types.SimpleNamespace(db=d, s=types.SimpleNamespace(data_dir=tmp))
    try:
        # ① 入队幂等：同一会话写两次仍只有一行，last_at 跟着最新
        m.enqueue_extract(d, ["sA"], client="doubao-workbench")
        first = qrows(d)["sA"]["first_at"]
        m.enqueue_extract(d, ["sA"], client="doubao")
        rows = qrows(d)
        ok1 = len(rows) == 1 and rows["sA"]["first_at"] == first \
            and rows["sA"]["client"] == "doubao" and rows["sA"]["tries"] == 0
        print("%s 入队幂等（一行、first_at 不动、client 跟着最新）" % ("PASS" if ok1 else "FAIL"))
        res.append(ok1)

        # ② 静默窗没过：刚入队不消费
        r2 = m.consume_queue_once(st, limit=5, quiet_sec=45)
        ok2 = r2["sessions"] == 0 and r2["removed"] == 0 and len(qrows(d)) == 1
        print("%s 静默窗未到不消费" % ("PASS" if ok2 else "FAIL"))
        res.append(ok2)

        # ③ 到点：按水位增量抽，抽完删行
        seed(d, "sA", 8)
        m.set_cursor(d, "sA", 5, note="done")
        d.execute("UPDATE extract_queue SET last_at=? WHERE session_id='sA'", (OLD,))
        d.commit()
        calls = []

        def fake_run_shadow(store, sid, rows_, **kw):
            calls.append({"sid": sid, "rows": len(rows_), **kw})
            return {"cand": 2, "add": 1, "noop": 1, "dropped": 0, "saved": 1}

        orig = m.run_shadow
        m.run_shadow = fake_run_shadow
        try:
            r3 = m.consume_queue_once(st, limit=5, quiet_sec=45)
            ok3 = (r3["sessions"] == 1 and r3["cand"] == 2 and r3["add"] == 1
                   and calls and calls[0]["sid"] == "sA" and calls[0]["start"] == 5
                   and calls[0]["advance_cursor"] is True and "sA" not in qrows(d))
            print("%s 到点消费：start=水位、推水位、抽完删行" % ("PASS" if ok3 else "FAIL"))
            res.append(ok3)

            # ④ 追平（水位已到末尾）与太短（<3 行）都直接清掉，不调模型
            seed(d, "sB", 6)
            m.set_cursor(d, "sB", 6, note="done")
            seed(d, "sC", 2)
            m.enqueue_extract(d, ["sB", "sC"])
            d.execute("UPDATE extract_queue SET last_at=?", (OLD,))
            d.commit()
            calls.clear()
            r4 = m.consume_queue_once(st, limit=5, quiet_sec=45)
            ok4 = (r4["sessions"] == 0 and r4["skipped"] == 2 and r4["removed"] == 2
                   and not calls and not qrows(d))
            print("%s 追平/太短会话直接清掉、不烧模型" % ("PASS" if ok4 else "FAIL"))
            res.append(ok4)

            # ⑤ 连败 5 次丢行；前 4 次只计数并推迟重试
            def boom_run_shadow(store, sid, rows_, **kw):
                raise RuntimeError("模型 502")

            m.run_shadow = boom_run_shadow
            seed(d, "sD", 8)
            m.enqueue_extract(d, ["sD"])
            drop_at = None
            for i in range(5):
                d.execute("UPDATE extract_queue SET last_at=? WHERE session_id='sD'", (OLD,))
                d.commit()
                r5 = m.consume_queue_once(st, limit=5, quiet_sec=45)
                if "sD" not in qrows(d):
                    drop_at = i + 1
                    break
                okpush = qrows(d)["sD"]["last_at"] != OLD
                if not okpush:
                    drop_at = -1
                    break
            ok5 = drop_at == 5
            print("%s 连败 5 次丢弃（实际第 %s 次）" % ("PASS" if ok5 else "FAIL", drop_at))
            res.append(ok5)
        finally:
            m.run_shadow = orig
    finally:
        try:
            d.conn.close()
        except Exception:
            pass
        shutil.rmtree(tmp, ignore_errors=True)

    print("\n%d/%d 通过" % (sum(res), len(res)))
    return 0 if all(res) else 1


if __name__ == "__main__":
    raise SystemExit(main())
