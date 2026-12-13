# -*- coding: utf-8 -*-
"""声明式问法匹配（0.6.61）的确定性测试：不联网、不建库。

守四件事：
1. 一字不差 → 第 3 档；问句多几个字 → 第 2 档；改一两个字 → 第 1 档；无关 → 0；
2. 太短的问法（<3 字）不参与匹配（避免「多大」这种把半库都点亮）；
3. 口语前缀（请问/你还记得）剥掉后还能对上；
4. best() 一条记忆多行问法时取最高档，且按档位排序、同一 mid 只出一次。

跑法：python scripts/test_alias_match.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from mnemo.alias import best, coverage, norm, score  # noqa: E402

CARD = "mem_210329d7128a43e6"
OTHER = "mem_9579d979791f4a5c"


def check(cond, msg, fails):
    if cond:
        print("PASS  " + msg)
    else:
        print("FAIL  " + msg)
        fails.append(msg)


def main() -> int:
    fails = []

    check(norm("我 多大？") == "我多大", "归一化去掉空白与问号", fails)
    check(score("我多大", "我多大") == 3, "一字不差 = 3 档", fails)
    check(score("我今年多大", "我今年多大了") == 2, "问句多一个「了」= 2 档（问法整段在内）", fails)
    check(score("我身体有什么毛病", "我身体有什么毛病") == 3, "长问法一字不差 = 3 档", fails)
    check(score("我身体有什么毛病", "我身体到底有什么毛病啊") >= 2, "插了「到底…啊」仍能对上（填充词被剥）", fails)
    check(score("我干什么工作", "我是干什么工作的") >= 1, "换个说法至少要进 1 档以上", fails)
    check(score("我住哪儿", "今天天气怎么样") == 0, "无关问句 = 0", fails)
    check(score("多大", "我多大") == 0, "2 字问法不参与（min_len=3）", fails)
    check(score("我身高体重多少", "请问我身高体重多少") == 3, "口语前缀剥掉后可判一字不差", fails)
    check(score("我住哪儿", "你还记得我住哪儿吗") >= 2, "「你还记得…吗」也能对上", fails)

    cov = coverage("我身体有什么毛病", "我身体有什么毛病")
    check(cov > 0.99, "自比对覆盖率 = 1（实际 %.2f）" % cov, fails)
    check(coverage("我住哪儿", "今天天气怎么样") < 0.3, "无关对覆盖率很低", fails)

    rows = [(CARD, "我多大"), (CARD, "我身体有什么毛病"), (CARD, "我住哪儿"),
            (OTHER, "我今年多大"), ("mem_x", "今天天气")]
    hits = best("我身体有什么毛病", rows)
    check(hits and hits[0][0] == CARD and hits[0][1] == 3, "命中最硬的那条排第一", fails)
    check(len([m for m, _ in hits if m == CARD]) == 1, "同一 mid 只出现一次", fails)
    check(all(s >= 1 for _, s in hits), "返回的档位都 >= 1", fails)
    check(best("完全无关的一句话", rows) == [], "全无关时返回空表", fails)
    hits2 = best("我今年多大了", rows)
    check({m for m, _ in hits2} == {OTHER}, "同族问法优先命中写得更全的那条（%s）" % hits2, fails)
    check(hits2[0][1] >= hits2[-1][1], "按档位降序", fails)

    print("")
    if fails:
        print("失败 %d 项" % len(fails))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
