# -*- coding: utf-8 -*-
"""断点续抽 + 按字数装箱的回归测试。

背景（2026-12-11）：分窗能把覆盖率从 5.8% 抬到 100%，但一场 62 轮会话要 258 秒
（≈4.2s/轮），455 条会话全量重抽不现实。所以要两件事：
① 水位：只抽新增轮次（extract_cursor 表）；
② 装箱：一个窗超过字符预算时按轮界拆段，不许静默截掉尾部。

跑法：python scripts/test_extract_cursor.py
"""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mnemo import db as dbmod        # noqa: E402
from mnemo import extract_v2 as m    # noqa: E402


def rows_of(n, pad=0):
    return [dict(role="user" if i % 2 == 0 else "assistant",
                 content="第%d轮内容%s" % (i, "补" * pad), ts=i) for i in range(n)]


def turns_in(text):
    """把文本里出现的绝对轮号取出来（行首是 '[n]'）。"""
    out = set()
    for line in text.splitlines():
        if line.startswith("[") and "]" in line:
            try:
                out.add(int(line[1:line.index("]")]))
            except Exception:
                pass
    return out


def main() -> int:
    res = []

    # ① 水位起点：start=48 只覆盖 44..60（带 4 轮接续上下文，不回头抽开场）
    wins = m.build_session_windows(rows_of(60), window=12, overlap=4, start=48)
    cov = set().union(*[turns_in(w) for w in wins]) if wins else set()
    ok1 = cov and min(cov) >= 45 and max(cov) == 60 and 0 not in cov
    print(f"{'PASS' if ok1 else 'FAIL'} start=48：{len(wins)} 窗，覆盖 {sorted(cov)[:3]}..{max(cov) if cov else 0}，不含第 0 轮")
    res.append(ok1)

    # ② start=0 与不传 start 完全一致（默认行为不变）
    ok2 = m.build_session_windows(rows_of(40), window=12, overlap=4, start=0) == \
          m.build_session_windows(rows_of(40), window=12, overlap=4)
    print(f"{'PASS' if ok2 else 'FAIL'} start=0 等价于不传")
    res.append(ok2)

    # ③ 长内容装箱：不截断、不超预算、每轮都在
    long_rows = rows_of(12, pad=260)      # 每行约 290 字，12 轮约 3500 字 > 2500
    texts = m.build_session_windows(long_rows, window=12, overlap=0, max_chars=2500)
    ok3 = (len(texts) >= 2 and all(len(t) <= 2700 for t in texts)
           and set().union(*[turns_in(t) for t in texts]) == set(range(1, 13))
           and all("第%d轮内容" % i in texts[0] + texts[-1] for i in (0, 11)))
    print(f"{'PASS' if ok3 else 'FAIL'} 超预算拆成 {len(texts)} 段，12 轮全在、均未超预算、结尾轮未丢")
    res.append(ok3)

    # ④ 水位表往返（临时库）
    import shutil
    td = tempfile.mkdtemp()
    d = dbmod.Database(Path(td) / "t.db")
    try:
        ok4a = m.get_cursor(d, "s1") == 0
        m.set_cursor(d, "s1", 62, note="win=12")
        m.set_cursor(d, "s1", 80, note="win=12 again")
        ok4 = ok4a and m.get_cursor(d, "s1") == 80 and m.get_cursor(d, "s2") == 0
        print(f"{'PASS' if ok4 else 'FAIL'} 水位往返：空=0、写入 62 再覆盖 80、别条会话不受影响")
        res.append(ok4)
    finally:
        try:
            d.conn.close()
        except Exception:
            pass
        shutil.rmtree(td, ignore_errors=True)

    # ⑤ 水位追平后不再重抽：start>=轮数 时 run_shadow 直接返回 no_new（不碰模型、不碰库）
    st = None
    stats = m.run_shadow(st, "s3", rows_of(10), dry=True, window=12, start=10)
    ok5 = stats.get("skipped") == "no_new" and stats.get("cand") == 0
    print(f"{'PASS' if ok5 else 'FAIL'} 水位追平：start=轮数 → {stats.get('skipped')}，候选 0，未调模型")
    res.append(ok5)

    print(f"\n{sum(res)}/{len(res)} 通过")
    return 0 if all(res) else 1


if __name__ == "__main__":
    raise SystemExit(main())
