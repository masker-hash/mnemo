# -*- coding: utf-8 -*-
"""夜跑收尾体检（固定探针）的回归测试。

背景（2026-12-12）：写库之后有没有把检索写坏，过去只能人工跑 129 题才知道。
现在 nightly() 写完立刻跑 6 条固定探针（只读、不 touch），把 hit1/hitk 写进统计行，
趋势表里一眼能看出"哪一晚掉分了"。

这里用假 store 守住三件事：
1. 全中 → 6/6；2. 错一条 → 5/6 且 miss 记到那条；3. search 抛异常/没有 search 都不许炸。

跑法：python scripts/test_nightly_probe.py
"""
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mnemo import extract_v2 as m    # noqa: E402


def store_with(answers):
    """answers: query -> [ids]；找不到的 query 返回空。"""
    def search(q, k=5, touch=False):
        return {"results": [{"id": i} for i in answers.get(q, [])][:k]}
    return types.SimpleNamespace(search=search)


def main() -> int:
    res = []
    gold = {q: [mid] for q, mid in m.NIGHTLY_PROBES}
    assert len(m.NIGHTLY_PROBES) == 6, len(m.NIGHTLY_PROBES)

    # ① 全中
    p = m.health_probe(store_with(gold))
    ok1 = p["n"] == 6 and p["hit1"] == 6 and p["hitk"] == 6 and not p["miss"]
    print("%s 全中：%s/%s" % ("PASS" if ok1 else "FAIL", p["hit1"], p["n"]))
    res.append(ok1)

    # ② 一条错位（金标排第二 → hit1 掉、hitk 仍在）+ 一条整条没返回
    q1, mid1 = m.NIGHTLY_PROBES[0]
    q2, _ = m.NIGHTLY_PROBES[1]
    ans = dict(gold)
    ans[q1] = ["mem_other", mid1]
    ans[q2] = []
    p2 = m.health_probe(store_with(ans))
    ok2 = (p2["n"] == 5 and p2["hit1"] == 4 and p2["hitk"] == 5
           and p2["miss"] == [q2])
    print("%s 错位+缺答：n=%s hit1=%s hitk=%s miss=%s"
          % ("PASS" if ok2 else "FAIL", p2["n"], p2["hit1"], p2["hitk"], p2["miss"]))
    res.append(ok2)

    # ③ 异常与无 search 都要软失败
    def boom(q, k=5, touch=False):
        raise RuntimeError("vec 挂了")
    p3 = m.health_probe(types.SimpleNamespace(search=boom))
    ok3 = p3["n"] == 0 and p3["hit1"] == 0
    p4 = m.health_probe(types.SimpleNamespace())
    ok4 = p4.get("skipped") == "no search"
    print("%s 异常软失败：n=%s ；缺 search：%s" % ("PASS" if ok3 and ok4 else "FAIL", p3["n"], p4.get("skipped")))
    res.append(ok3 and ok4)

    # ④ 老签名（没有 touch 参数）也能跑
    def legacy(q, k=5):
        return {"results": [{"id": mid} for qq, mid in m.NIGHTLY_PROBES if qq == q]}
    p5 = m.health_probe(types.SimpleNamespace(search=legacy))
    ok5 = p5["n"] == 6 and p5["hit1"] == 6
    print("%s 老签名兼容：%s/%s" % ("PASS" if ok5 else "FAIL", p5["hit1"], p5["n"]))
    res.append(ok5)

    print("\n%d/%d 通过" % (sum(res), len(res)))
    return 0 if all(res) else 1


if __name__ == "__main__":
    raise SystemExit(main())
