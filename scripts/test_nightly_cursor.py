# -*- coding: utf-8 -*-
"""日任务「按水位只抽新增」的回归测试。

背景（2026-12-12）：nightly() 原来每晚对最近 N 个会话整场重抽，第二晚把第一晚的
活又干一遍（再走一次判官+去重），纯烧调用。而且整场当一次模型调用会静默截尾。
现在：日任务固定分窗（默认 12，或 policy.extract.window_turns），并按 extract_cursor
只抽新增轮次，追平的会话直接跳过。

这里不调模型：把 run_shadow 换成假的，只看"传给它的 window/start/advance_cursor"。

跑法：python scripts/test_nightly_cursor.py
"""
import shutil
import sys
import tempfile
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mnemo import db as dbmod        # noqa: E402
from mnemo import extract_v2 as m    # noqa: E402


def seed(db, sid, n, base_ts):
    for i in range(n):
        ts = "2026-12-1%dT%02d:%02d:00Z" % (1 + i // 100, base_ts // 60 % 24, (base_ts + i) % 60)
        # talker 必填 owner：第32层起日任务只取主人自己的会话（qq 群聊曾被抽进库）
        db.execute(
            "INSERT INTO short_talk(session_id,role,content,ts,expire_at,talker) VALUES(?,?,?,?,?,?)",
            (sid, "user" if i % 2 == 0 else "assistant", "第%d轮" % i, ts,
             "2027-01-01T00:00:00Z", "owner"))


def main() -> int:
    res = []
    tmp = tempfile.mkdtemp(prefix="mnemo_night_cursor_")
    d = dbmod.Database(Path(tmp) / "t.db")
    try:
        seed(d, "sA", 20, 1)      # 已追平（cursor=20）
        seed(d, "sB", 10, 1000)   # 新增 6 轮（cursor=4）
        m.set_cursor(d, "sA", 20, note="done")
        m.set_cursor(d, "sB", 4, note="done")

        calls = []

        def fake_run_shadow(store, sid, rows, **kw):
            calls.append({"sid": sid, "rows": len(rows), **kw})
            return {"cand": 2, "add": 1, "noop": 1, "dropped": 0, "saved": 2,
                    "update": 0, "unjudged": 0}

        # ① 默认（use_cursor=None → policy 默认 1）：只跑 sB，从第 4 轮起，分窗 12
        m.run_shadow, orig = fake_run_shadow, m.run_shadow
        try:
            st = types.SimpleNamespace(db=d, s=types.SimpleNamespace(data_dir=tmp))
            t1 = m.nightly(st, sessions=2, cap=10)
            ok1 = (t1["sessions"] == 1 and t1["skipped_sessions"] == 1
                   and len(calls) == 1 and calls[0]["sid"] == "sB"
                   and calls[0]["start"] == 4 and calls[0]["window"] == 12
                   and calls[0]["advance_cursor"] is True
                   and t1["new_turns"] == 6 and t1["cursor"] is True)
            print("%s 水位：跳过追平会话、只抽新增（start=%s win=%s）"
                  % ("PASS" if ok1 else "FAIL",
                     calls[0]["start"] if calls else None, calls[0]["window"] if calls else None))
            res.append(ok1)

            # ② 关掉水位：两场都跑、从 0 起、不推水位（旧行为）
            calls.clear()
            t2 = m.nightly(st, sessions=2, cap=10, use_cursor=False)
            ok2 = (t2["sessions"] == 2 and t2["skipped_sessions"] == 0
                   and all(c["start"] == 0 and c["advance_cursor"] is False for c in calls)
                   and all(c["window"] == 12 for c in calls))
            print("%s 关水位：两场全跑、start=0、不推水位" % ("PASS" if ok2 else "FAIL"))
            res.append(ok2)

            # ③ 显式给 window 时用它（不再强制 12）
            calls.clear()
            m.nightly(st, sessions=2, cap=10, window=8)
            ok3 = all(c["window"] == 8 for c in calls)
            print("%s 显式 window=8 生效" % ("PASS" if ok3 else "FAIL"))
            res.append(ok3)

            # ④ 统计行带上新轮数 / 跳过数 / 窗宽 / 水位开关
            import json
            p = Path(tmp) / "extract_nightly_stats.jsonl"
            last = json.loads(p.read_text(encoding="utf-8").splitlines()[-1])
            ok4 = (last["window"] == 8 and last["cursor"] == 1
                   and last["skipped_sessions"] == 1 and last["new_turns"] == 6)
            print("%s 统计行含 new_turns/skipped/window/cursor" % ("PASS" if ok4 else "FAIL"))
            res.append(ok4)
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
