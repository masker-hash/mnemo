# -*- coding: utf-8 -*-
"""夜间抽取批处理：按水位只抽新增轮次，带时间预算与单场上限。

为什么单独写一个脚本而不是塞进调度器：分窗 + 判官 + 去重的单场成本是秒级到十分钟级
（实测 62 轮 322s、214 轮增量 54 轮 387s），放调度器里会把服务进程占住。
单独进程跑，跑完就退，失败也不影响服务。

三条硬护栏（都是这一晚实测出来的教训）：
1. 水位（extract_cursor）：只抽新增轮次，避免每晚把整场重抽一遍。
2. 预算（--budget-s）：到点就停，剩下的下次接着来；宁可少抽，不可跑不完。
3. 单场上限（--max-new）：一场积压太多轮（比如 1785 轮的合集）只取最近 N 轮，
   并且不推进水位到全部——只推到实际处理到的位置，剩下的留给下一晚。
   注意预算的粒度是"场"：只在两场之间检查 --budget-s，单场本身就超预算时没法中途打断
   （实测一场 214 轮要 15~20 分钟）。要更细的预算得在 stage1 循环里加钩子，暂未做。

默认 dry：不写候选、不推水位。要真跑加 --write。

跑法：
  python scripts/run_extract_nightly.py --sessions 3 --window 12 --judge --budget-s 600
  python scripts/run_extract_nightly.py --sessions 3 --window 12 --judge --dedupe --write
"""
import argparse
import logging
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mnemo import extract_v2 as ex      # noqa: E402
from mnemo import store as store_mod    # noqa: E402


def pick_sessions(db, limit: int, min_turns: int = 8) -> list[dict]:
    """按最近活动排序，取"有新增轮次"的会话；顺带算出还剩多少没抽。"""
    rows = db.q(
        "SELECT session_id, COUNT(*) AS n, MAX(ts) AS last_ts FROM short_talk "
        "WHERE session_id IS NOT NULL AND session_id<>'' GROUP BY session_id "
        "HAVING n >= ? ORDER BY last_ts DESC LIMIT ?", (min_turns, max(limit * 3, limit)))
    out = []
    for r in rows:
        done = ex.get_cursor(db, r["session_id"])
        if done >= int(r["n"]):
            continue
        out.append({"session_id": r["session_id"], "n": int(r["n"]),
                    "done": done, "new": int(r["n"]) - done})
        if len(out) >= limit:
            break
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sessions", type=int, default=3, help="最多处理几场")
    # 显式给一个 --session：不给的话 argparse 会把 "--session xxx" 当成 "--sessions" 的
    # 缩写（前缀匹配），把会话 id 当成了"处理 89 场"，真跑起来会一口气动全库。
    # 2026-12-12 踩过：本想只跑一场，日志打出"计划处理 89 场（真跑）"，进程被我急停。
    ap.add_argument("--session", default=None, help="只处理这一场（会话 id）")
    ap.add_argument("--min-turns", type=int, default=8, help="太短的会话跳过")
    ap.add_argument("--max-new", type=int, default=120, help="单场最多新抽多少轮（积压时只取最近这些）")
    ap.add_argument("--window", type=int, default=12)
    ap.add_argument("--judge", action="store_true", help="开判官")
    ap.add_argument("--dedupe", action="store_true", help="开同批语义去重")
    ap.add_argument("--budget-s", type=int, default=600, help="总时间预算（秒），到点就停")
    ap.add_argument("--write", action="store_true", help="真跑（写候选并推水位）；默认 dry")
    ap.add_argument("--promote", action="store_true", help="跑完顺手晋升（会写 memory，只配合 --write）")
    ap.add_argument("--promote-limit", type=int, default=20)
    ap.add_argument("--promote-cap", type=int, default=None,
                    help="晋升日配额（覆盖 policy.extract.promote_daily_cap）；0=不限")
    a = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    st = store_mod.MemoryStore(store_mod.Settings.from_env())
    if a.session:
        rows = ex._session_rows(st.db, a.session)
        todos = [{"session_id": a.session, "n": len(rows),
                  "done": ex.get_cursor(st.db, a.session), "new": 0}] if rows else []
        if not todos:
            print("会话 %s 没有轮次或不存在" % a.session)
            return 1
        todos[0]["new"] = todos[0]["n"] - todos[0]["done"]
    else:
        todos = pick_sessions(st.db, a.sessions, a.min_turns)
    print("计划处理 %d 场（预算 %ds，单场上限 %d 轮，%s）"
          % (len(todos), a.budget_s, a.max_new, "真跑" if a.write else "dry"))

    t0 = time.time()
    # 预算做成绝对时间戳传进去：到点停在窗与窗之间，单场也能被打断（原来只能两场之间停）。
    deadline = (t0 + a.budget_s) if a.budget_s > 0 else None
    done_n = skipped = 0
    for t in todos:
        if deadline is not None and time.time() > deadline:
            print("预算用完，剩下的留到下次")
            break
        start = t["done"]
        if t["new"] > a.max_new:                 # 积压太多：只取最近 max_new 轮
            start = t["n"] - a.max_new
            print("%-16s 积压 %d 轮，只抽最近 %d 轮（%s）"
                  % (t["session_id"][:16], t["new"], a.max_new,
                     "水位先推到实际抽完的位置" if a.write else "dry：水位不动，下次仍从这里开始"))
        rows = ex._session_rows(st.db, t["session_id"])
        if len(rows) < a.min_turns:
            skipped += 1
            continue
        s = ex.run_shadow(st, t["session_id"], rows, dry=not a.write,
                          judge=(True if a.judge else None), dedupe=(True if a.dedupe else None),
                          window=a.window, start=start, advance_cursor=a.write,
                          deadline=deadline)
        print("%-16s 轮=%-4d 自%3d 窗=%-2d 候选=%-3d ADD=%-2d NOOP=%-3d 并重=%-2d %sms%s"
              % (t["session_id"][:16], len(rows), start + 1, s.get("windows", 1),
                 s.get("cand", 0), s.get("add", 0), s.get("noop", 0),
                 s.get("dup_merged", 0), s.get("ms1"),
                 (" 停@%d（预算到点）" % s.get("rows_done", 0)) if s.get("stopped") else ""))
        done_n += 1

    if a.promote and a.write:
        res = ex.promote_pending(st, limit=a.promote_limit, dry=False, daily_cap=a.promote_cap)
        if res.get("note"):
            print("晋升未执行：%s" % res["note"])
        print("晋升：写 %d、并入 %d、重复跳过 %d、太短 %d"
              % (res["promoted"], res["merged"], res["dup_skipped"], res["skipped"]))
    elif a.promote:
        res = ex.promote_pending(st, limit=a.promote_limit, dry=True, daily_cap=a.promote_cap)
        if res.get("note"):
            print("晋升未执行：%s" % res["note"])
        print("晋升（dry）：可写 %d、重复 %d、太短 %d"
              % (len([x for x in res["items"] if x.get("ok")]), res["dup_skipped"], res["skipped"]))

    print("\n完成 %d 场、跳过 %d 场，用时 %.0fs" % (done_n, skipped, time.time() - t0))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
