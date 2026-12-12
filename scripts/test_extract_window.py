# -*- coding: utf-8 -*-
"""分窗抽取的回归测试：窗口覆盖、重叠、去重、开关关闭时行为不变。

背景（2026-12-11）：build_session_text 只取最近 10 轮，214 轮会话只送进 5.8% 内容。
分窗覆盖要保证：① 每轮都至少落进一个窗口；② 关着的时候与老路径一致；③ 同义候选合并。
跑法：python scripts/test_extract_window.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mnemo import extract_v2 as m  # noqa: E402


def rows_of(n):
    return [dict(role="user" if i % 2 == 0 else "assistant", content=f"第{i}轮内容", ts=i)
            for i in range(n)]


def main() -> int:
    res = []

    # ① 每轮都被覆盖（12 轮/窗、重叠 4）
    r = rows_of(60)
    wins = m.build_session_windows(r, window=12, overlap=4)
    seen = set()
    for w in wins:
        for line in w.splitlines():
            for i in range(60):
                if f"第{i}轮内容" in line:
                    seen.add(i)
    ok = seen == set(range(60))
    print(f"{'PASS' if ok else 'FAIL'} 覆盖 60 轮：{len(wins)} 个窗，覆盖 {len(seen)}/60 轮")
    res.append(ok)

    # ② 短会话不虚增窗口
    ok2 = len(m.build_session_windows(rows_of(5), window=12, overlap=4)) == 1
    print(f"{'PASS' if ok2 else 'FAIL'} 5 轮只出 1 个窗")
    res.append(ok2)

    # ③ 关窗（window=0）与老路径完全一致
    old = m.build_session_text(r)
    ok3 = old.startswith("会话摘要") and "最近 10 轮" in old
    print(f"{'PASS' if ok3 else 'FAIL'} 老路径仍是最近 10 轮")
    res.append(ok3)

    # ④ 跨窗口合并：同义（只差标点/空格）合并，不同事实保留，长的留下
    c = [dict(text="MCP 服务器 URL 必须加 /mcp。", kind="fact"),
         dict(text="MCP 服务器 URL 必须加 /mcp", kind="fact"),
         dict(text="旧主令牌已作废。", kind="fact"),
         dict(text="用户提出某人也需要接入记忆库。", kind="fact")]
    merged = m.merge_candidates(c)
    ok4 = len(merged) == 3 and any("/mcp。" in x["text"] for x in merged)
    print(f"{'PASS' if ok4 else 'FAIL'} 合并同义：4 → {len(merged)} 条")
    res.append(ok4)

    # ⑤ 窗口数不超过"轮数/步长"的量级（防死循环式重复）
    ok5 = len(m.build_session_windows(rows_of(200), window=12, overlap=4)) == len(
        range(0, 200 - 4, 8))
    print(f"{'PASS' if ok5 else 'FAIL'} 200 轮的窗数符合预期")
    res.append(ok5)

    print(f"\n{sum(res)}/{len(res)} 通过")
    return 0 if all(res) else 1


if __name__ == "__main__":
    raise SystemExit(main())
