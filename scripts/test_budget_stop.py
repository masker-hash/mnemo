# -*- coding: utf-8 -*-
"""预算中断（deadline）的回归测试：到点停在窗与窗之间，水位只推到真正抽完的位置。

背景（2026-12-12）：夜跑脚本的 --budget-s 只在"两场之间"检查，单场自己一跑就是
15~20 分钟（214 轮），预算形同虚设。改成把 deadline 传进 run_shadow，在窗与窗之间停：
- 一个窗是一次不可分割的模型调用，最坏超预算是"一个窗"（30~90s），不是一整场；
- 水位必须推到**已完成那些窗覆盖到的位置**，不能一把推到会话末尾，
  否则被跳过的那一截（1785 轮里 600~1400 轮）以后永远抽不到。

跑法：python scripts/test_budget_stop.py
"""
import sys
import tempfile
import shutil
import time as _time
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mnemo import db as dbmod        # noqa: E402
from mnemo import extract_v2 as m    # noqa: E402


class StubStore:
    """run_shadow 只用到 .s 和 .db；抽/评分/判定全被替换掉，不碰模型。"""

    def __init__(self, db):
        self.s = None
        self.db = db


def rows_of(n):
    return [{"role": "user" if i % 2 else "assistant",
             "content": "第 %d 轮的正文，足够长到能算窗口。" % i, "ts": i} for i in range(n)]


def install_stubs(clock, per_call=100.0):
    """把模型相关三段换成桩：stage1 每调一次把假时钟往前推 per_call 秒。"""

    def fake_stage1(_s, text):
        clock[0] += per_call
        return ([{"text": "候选-%d" % int(clock[0]), "kind": "fact",
                  "confidence": 0.9, "quote": "q", "turn_ids": []}], {"ms": 1})

    m.stage1 = fake_stage1
    m.gate_scores = lambda store, cands: [
        {"cand": c, "similar": [],
         "gates": {"future_utility": 0.9, "novelty": 0.5, "factual": 1.0,
                   "safe": True, "process_report": ""}} for c in cands]
    m.decide = lambda s, scored: [{"action": "NOOP", "reason": "test"} for _ in scored]
    # 只替换 time.time（假时钟），其余时间函数保持真实
    m.time = types.SimpleNamespace(time=lambda: clock[0], strftime=_time.strftime,
                                   gmtime=_time.gmtime, localtime=_time.localtime)


def main() -> int:
    res = []
    td = tempfile.mkdtemp()
    d = dbmod.Database(Path(td) / "b.db")
    try:
        clock = [0.0]
        install_stubs(clock)
        st = StubStore(d)
        rows = rows_of(40)      # window=12 overlap=4 → step=8 → 5 个窗：0/8/16/24/32

        # ① 切窗计划带区间：首尾衔接、最后一个 until 必须等于轮数
        plan = m.build_session_window_spans(rows, window=12, overlap=4)
        ok1 = (len(plan) == 5 and plan[0]["first"] == 0 and plan[-1]["until"] == 40
               and all(p["until"] > p["first"] for p in plan)
               and all(p["texts"] for p in plan))
        print(f"{'PASS' if ok1 else 'FAIL'} 切窗区间：{len(plan)} 个窗、"
              f"首 {plan[0]['first']}、末 until {plan[-1]['until']}")
        res.append(ok1)

        # ② 不给 deadline：全跑完，水位推到末尾
        clock[0] = 0.0
        s2 = m.run_shadow(st, "s_full", rows, dry=False, window=12, start=0,
                          advance_cursor=True, judge=False, dedupe=False)
        cur2 = m.get_cursor(d, "s_full")
        ok2 = (s2["stopped"] is False and s2["windows"] == 5
               and s2["rows_done"] == 40 and cur2 == 40)
        print(f"{'PASS' if ok2 else 'FAIL'} 不设预算：窗 {s2['windows']}、"
              f"rows_done {s2['rows_done']}、水位 {cur2}")
        res.append(ok2)

        # ③ 给 deadline=250s、每窗 100s：停在第三窗之后（覆盖到第 28 轮），水位 28 不是 40
        clock[0] = 0.0
        s3 = m.run_shadow(st, "s_cut", rows, dry=False, window=12, start=0,
                          advance_cursor=True, judge=False, dedupe=False, deadline=250.0)
        cur3 = m.get_cursor(d, "s_cut")
        ok3 = (s3["stopped"] is True and s3["windows"] == 3
               and s3["rows_done"] == 28 and cur3 == 28)
        print(f"{'PASS' if ok3 else 'FAIL'} 预算到点：窗 {s3['windows']}、"
              f"rows_done {s3['rows_done']}、水位 {cur3}（应 28，不是 40）")
        res.append(ok3)

        # ④ 断点续抽：从水位 28 再来一次，第一个窗的 until 继续往后走，不重复前面的
        clock[0] = 0.0
        s4 = m.run_shadow(st, "s_cut", rows, dry=False, window=12, start=28,
                          advance_cursor=True, judge=False, dedupe=False)
        cur4 = m.get_cursor(d, "s_cut")
        ok4 = (s4["stopped"] is False and s4["rows_done"] == 40 and cur4 == 40
               and s4["windows"] == 2)
        print(f"{'PASS' if ok4 else 'FAIL'} 续抽：从 28 起窗 {s4['windows']} 个、"
              f"水位 {cur4}")
        res.append(ok4)

        # ⑤ 一个窗都没跑完就超预算：也必须跑完第一个窗（不能什么都不做就返回）
        clock[0] = 0.0
        s5 = m.run_shadow(st, "s_one", rows, dry=False, window=12, start=0,
                          advance_cursor=True, judge=False, dedupe=False, deadline=-1)
        ok5 = s5["windows"] == 1 and s5["rows_done"] == 12 and s5["stopped"] is True
        print(f"{'PASS' if ok5 else 'FAIL'} deadline 已过：至少跑完 1 个窗、"
              f"水位 {m.get_cursor(d, 's_one')}")
        res.append(ok5)

        print(f"\n{sum(res)}/{len(res)} 通过")
        return 0 if all(res) else 1
    finally:
        try:
            d.conn.close()
        except Exception:
            pass
        shutil.rmtree(td, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
