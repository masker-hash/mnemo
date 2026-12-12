# -*- coding: utf-8 -*-
"""判官对位的回归测试：编号不可靠时不许把 A 的结论按到 B 头上。

背景（2026-12-11 实测）：12 条一批里模型从 0 开始编号，按 i-1 硬对位会整体错位，
一次真跑里 ADD 从 2 变成 6 —— 该丢的又回来了，而且日志上看不出来。
跑法：python scripts/test_judge_parse.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mnemo import extract_v2 as m  # noqa: E402


def _fake(content):
    def _llm(settings, prompt, text, max_tokens=1200, timeout=90.0):
        return content, 1, 1
    return _llm


def case(name, content, texts, expect):
    old = m._llm
    m._llm = _fake(content)
    try:
        got = m.judge_utility(object(), texts)
    finally:
        m._llm = old
    ok = got == expect
    print(f"{'PASS' if ok else 'FAIL'} {name}: {got}")
    return ok


def _fake_multi(contents):
    """每次调用依次吐一条；最后一个一直重复。线程安全（投票是并发的）。"""
    import threading
    lock = threading.Lock()
    state = {"n": 0}

    def _llm(settings, prompt, text, max_tokens=1200, timeout=90.0):
        with lock:
            i = min(state["n"], len(contents) - 1)
            state["n"] += 1
        c = contents[i]
        if isinstance(c, Exception):
            raise c
        return c, 1, 1
    return _llm


def case_votes(name, contents, texts, expect, votes=3):
    old = m._llm
    m._llm = _fake_multi(contents)
    try:
        got = m.judge_utility(object(), texts, votes=votes)
    finally:
        m._llm = old
    ok = got == expect
    print(f"{'PASS' if ok else 'FAIL'} {name}: {got}")
    return ok


def case_multigroup(name, texts, expect):
    """一批超过 12 条会分组；第二批的结论必须写回绝对下标，不能覆盖第一批。"""
    import json as _json

    def _llm(settings, prompt, text, max_tokens=1200, timeout=90.0):
        # 用文末候选列表里的编号判断这是哪一组
        start = 13 if text.startswith("13)") else 1
        n = 3 if start == 13 else 12
        arr = [{"i": start + k, "keep": k == 1, "why": f"{start + k}"} for k in range(n)]
        return _json.dumps(arr, ensure_ascii=False), 1, 1

    old = m._llm
    m._llm = _llm
    try:
        got = m.judge_utility(object(), texts, votes=1)
    finally:
        m._llm = old
    ok = got == expect
    print(f"{'PASS' if ok else 'FAIL'} {name}: {len(got)} 条 {sorted(got)[:3]}…{sorted(got)[-2:]}")
    return ok


def main() -> int:
    texts = ["甲", "乙", "丙"]
    cases = [
        # 正常 1..N
        ("正常编号", '[{"i":1,"keep":true,"why":"留"},{"i":2,"keep":false,"why":"丢"},{"i":3,"keep":true,"why":"留"}]',
         texts, {0: (True, "留"), 1: (False, "丢"), 2: (True, "留")}),
        # 从 0 开始编号 → 必须按顺序对位，不能整体偏移
        ("从0编号", '[{"i":0,"keep":false,"why":"丢"},{"i":1,"keep":true,"why":"留"},{"i":2,"keep":false,"why":"丢"}]',
         texts, {0: (False, "丢"), 1: (True, "留"), 2: (False, "丢")}),
        # 编号乱序但条数相等 → 按顺序对位
        ("乱序编号", '[{"i":3,"keep":true,"why":"a"},{"i":1,"keep":false,"why":"b"},{"i":2,"keep":true,"why":"c"}]',
         texts, {0: (True, "a"), 1: (False, "b"), 2: (True, "c")}),
        # 条数不符 → 整组放弃（按没判过处理，不改动作）
        ("条数不符", '[{"i":1,"keep":true,"why":"留"}]', texts, {}),
        # 坏 JSON → 放弃
        ("坏JSON", '抱歉我无法判断', texts, {}),
    ]
    results = [case(*c) for c in cases]
    print()
    keep = '[{"i":1,"keep":true,"why":"留"}]'
    drop = '[{"i":1,"keep":false,"why":"丢"}]'
    # 投票：2 留 1 丢 → 留；1 留 2 丢 → 丢（与三票的到达顺序无关）
    results.append(case_votes("投票2留1丢", [keep, keep, drop], ["甲"], {0: (True, "留")}))
    results.append(case_votes("投票1留2丢", [drop, drop, keep], ["甲"], {0: (False, "丢")}))
    # 某票抛异常（网关抖动）→ 只剩两票，一留一丢 → 对半按 keep，不误杀
    results.append(case_votes("一票失败对半", [keep, drop, RuntimeError("boom")], ["甲"],
                              {0: (True, "留")}))
    # 三票全失败 → 视为没判过，不改动作
    results.append(case_votes("三票全失败", [RuntimeError("a"), RuntimeError("b"), RuntimeError("c")],
                              ["甲"], {}))
    # 15 条 → 两组（12+3）：第二批的结论必须写回绝对下标，不能覆盖第一批
    t15 = [f"条目{k}" for k in range(1, 16)]
    expect15 = {k - 1: (k == 2, str(k)) for k in range(1, 13)}
    expect15.update({k - 1: (k == 14, str(k)) for k in range(13, 16)})
    results.append(case_multigroup("跨组不串位", t15, expect15))

    print(f"\n{sum(results)}/{len(results)} 通过")
    return 0 if all(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
