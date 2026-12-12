# -*- coding: utf-8 -*-
"""同批语义去重的回归测试：编号对位、越界放弃、冲突不误删。

背景（2026-12-11 夜）：会话 d 判官留下的 24 条里，第 13、14 条是同一件备份事实的
两遍说法，字面 0.85 合并不上、判官按"有用吗"也判不出重复。所以加一次模型级去重。
去重是"删"操作，一旦编号错位就是错删，所以规矩与判官一致：编号严格落在本批 1..n
内，越界/自指/冲突一律整组放弃（宁可两条，不要错删）。

跑法：python scripts/test_semantic_dedupe.py
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mnemo import extract_v2 as m  # noqa: E402


def parse_with(start, n, items):
    return m._dedupe_parse(json.dumps(items, ensure_ascii=False), start, n)


def main() -> int:
    res = []

    # ① 基本：3 条里第 3 条并到第 1 条 → 丢下标 2、保留下标 0
    got = parse_with(0, 3, [{"keep": 1, "dup": [3]}])
    ok1 = got == {2: 0}
    print(f"{'PASS' if ok1 else 'FAIL'} 基本对位：{got}")
    res.append(ok1)

    # ② 第二批（start=12）：编号 13/15 必须对到绝对下标 14/12
    got = parse_with(12, 3, [{"keep": 13, "dup": [15]}])
    ok2 = got == {14: 12}
    print(f"{'PASS' if ok2 else 'FAIL'} 第二批绝对下标：{got}")
    res.append(ok2)

    # ③ 编号越界（0 或 n+1）整组放弃
    got = parse_with(0, 3, [{"keep": 0, "dup": [2]}, {"keep": 4, "dup": [2]}])
    ok3 = got == {}
    print(f"{'PASS' if ok3 else 'FAIL'} 越界整组放弃：{got}")
    res.append(ok3)

    # ④ 自指（keep 出现在 dup 里）放弃
    got = parse_with(0, 3, [{"keep": 1, "dup": [1]}])
    ok4 = got == {}
    print(f"{'PASS' if ok4 else 'FAIL'} 自指放弃：{got}")
    res.append(ok4)

    # ⑤ 冲突：已被合并掉的条目又被别的组当保留项 → 后一组放弃
    got = parse_with(0, 4, [{"keep": 1, "dup": [2]}, {"keep": 2, "dup": [3]}])
    ok5 = got == {1: 0}
    print(f"{'PASS' if ok5 else 'FAIL'} 冲突不误删：{got}")
    res.append(ok5)

    # ⑥ 同一目标准重复出现：只丢一次
    got = parse_with(0, 4, [{"keep": 1, "dup": [3]}, {"keep": 2, "dup": [3]}])
    ok6 = got == {2: 0}
    print(f"{'PASS' if ok6 else 'FAIL'} 重复目标只丢一次：{got}")
    res.append(ok6)

    # ⑦ 两条独立组并存
    got = parse_with(0, 6, [{"keep": 1, "dup": [2]}, {"keep": 4, "dup": [5, 6]}])
    ok7 = got == {1: 0, 4: 3, 5: 3}
    print(f"{'PASS' if ok7 else 'FAIL'} 两组并存：{got}")
    res.append(ok7)

    # ⑧ 脏数据（dup 不是列表、条目不是 dict、返回不是数组）一律不动
    got = (m._dedupe_parse('{"keep":1}', 0, 2) == {}
           and m._dedupe_parse(json.dumps([{"keep": 1, "dup": "2"}]), 0, 3) == {}
           and m._dedupe_parse("不是 JSON", 0, 3) == {})
    print(f"{'PASS' if got else 'FAIL'} 脏数据不合并")
    res.append(got)

    # ⑨ 三票合并：同一对要过半；方向冲突取票多的
    ok9 = (m._dedupe_vote([{1: 0}, {1: 0}, {}], 2) == {1: 0}
           and m._dedupe_vote([{1: 0}, {2: 0}, {1: 0}], 2) == {1: 0}
           and m._dedupe_vote([{1: 2}, {2: 1}, {1: 2}], 2) == {1: 2})
    print(f"{'PASS' if ok9 else 'FAIL'} 三票合并：2 票才认、方向冲突按票多")
    res.append(ok9)

    print(f"\n{sum(res)}/{len(res)} 通过")
    return 0 if all(res) else 1


if __name__ == "__main__":
    raise SystemExit(main())
