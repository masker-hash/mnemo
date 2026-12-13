# -*- coding: utf-8 -*-
"""缺席判定（absent.evaluate）的确定性测试：不联网，只验两段分流与缓存。

跑法：python scripts/test_absent_eval.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from mnemo import absent  # noqa: E402


class _DB:
    def __init__(self, pol):
        self._pol = pol

    def policy(self):
        return self._pol


class _Store:
    def __init__(self, pol):
        self.db = _DB(pol)
        self.s = type("S", (), {"llm_url": "", "llm_model": "", "llm_key": "",
                                "judge_timeout_ms": 1000})()


def res(sims):
    return [{"id": "m%d" % i, "sim": s, "title": "t%d" % i, "content": "c%d" % i}
            for i, s in enumerate(sims)]


def main():
    st = _Store({})
    # 1) 一条候选都没有 → 段 1 直判缺席
    d = absent.evaluate(st, "库里没有的问题", [])
    assert d["verdict"] == "absent" and d["stage"] == 1, d

    # 2) 分数够高 → 在场，不调模型
    d = absent.evaluate(st, "问句", res([0.72, 0.60, 0.5]))
    assert d["verdict"] == "present" and d["stage"] == 1, d

    # 3) 分数太低 → 缺席，理由里带阈值
    d = absent.evaluate(st, "问句", res([0.31, 0.30]))
    assert d["verdict"] == "absent" and "0.45" in d["why"], d

    # 4) 灰区 + absent.stage2=0 → 不复核，按在场放行（零调用档）
    st0 = _Store({"absent.stage2": 0})
    d = absent.evaluate(st0, "问句", res([0.55, 0.54]))
    assert d["verdict"] == "present" and d["stage"] == 1, d

    # 5) 灰区 + 没配模型 → skip（保守不拒答），不是 absent
    st1 = _Store({"absent.stage2": 1, "absent.cache_ttl": 0})
    d = absent.evaluate(st1, "问句", res([0.55, 0.54]))
    assert d["verdict"] == "skip" and d["stage"] == 2, d

    # 6) 灰区 + 复核说 absent → 段 2 判缺席；同一问句第二次走缓存，不再调模型
    calls = {"n": 0}
    real_review = absent.review
    absent._CACHE.clear()

    def fake_review(store, q, results, pol=None):
        calls["n"] += 1
        return {"verdict": "absent", "model": "fake"}

    absent.review = fake_review
    try:
        st2 = _Store({"absent.stage2": 1, "absent.cache_ttl": 600})
        d1 = absent.evaluate(st2, "同一句", res([0.55, 0.54]))
        d2 = absent.evaluate(st2, "同一句", res([0.55, 0.54]))
        assert d1["verdict"] == "absent" and d1["stage"] == 2, d1
        assert d2.get("cached") is True and calls["n"] == 1, (calls, d2)
    finally:
        absent.review = real_review
        absent._CACHE.clear()

    # 7) 复核说 partial → 软信号，不算缺席（判缺席会让真题大面积变空）
    absent.review = lambda store, q, results, pol=None: {"verdict": "partial"}
    try:
        d = absent.evaluate(_Store({"absent.stage2": 1, "absent.cache_ttl": 0}), "问句", res([0.5, 0.49]))
        assert d["verdict"] == "partial", d
    finally:
        absent.review = real_review

    print("absent 判定 7 项全过")


main()
