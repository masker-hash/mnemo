# -*- coding: utf-8 -*-
"""alias —— 记忆自己声明的「问法」，当成一条检索通道用（2026-12-13，0.6.60→0.6.61）。

**为什么还要单开一个模块**：0.6.60 把正文里「问法：A、B」那行搬进了 fts 的 questions 列，
索引确实有了（实测卡片 questions 里就躺着「我身体有什么毛病」），但问下去仍然进不了前五。
查清了两层原因：

1. **查询侧把话改了形**。`fts_query` 先 jieba 切词再把相邻短词拼短语，问「我身体有什么毛病」
   实际发出去的是 `"身体什么"`——一个库里根本不存在的字符串；问「我干什么工作」发的是
   `"干什么"`，卡片能进字面通道但也只是第 2 名。索引里有原句，查询却从不拿原句去对。
2. **评分侧专治「只靠字面命中」**。`fts_only_long_penalty`（0.65）规定：向量没召回到
   + 标题不沾题 → 打 6.5 折。这条刀是为「trigram 把问句切碎后误命中短条」准备的；
   可它分不清「误命中」和「用户问的正是这条自己写的问法」。卡片 276 字、标题是
   「画像｜人物与生活基本面」，两个字都不沾「打呼噜」，于是被打折，0.158 → 0.10，掉出前五。

所以这一层不碰 fts，也不碰打分刀，而是承认第三种证据：**问句与某条记忆自报的问法对上了**。
它比向量近邻更硬——用户问的话就是库自己写的入口，这不是"像"，是"对"。

匹配三档（越靠前越硬）：
  3 = 归一化后一字不差
  2 = 问法整段出现在问句里（问句比问法长，主人多说了几个字）
  1 = 二元组覆盖率 ≥ cov（问法被改动/多一两个「了」「的」）
  0 = 不认

只在「有没有」这层做判断，不用做排序权重微调：命中即由 alias 通道进候选，权重在
`channel_weights.alias`（默认 3.0）里定，另外在评分里豁免 `fts_only_*` 两道折价。
"""
from __future__ import annotations

import re
from functools import lru_cache

_PUNCT = re.compile(r"[\s，。、；：！？,.;:!?（）()\[\]【】「」\"'’‘“”…—\-~·]+")

# 问句开头常见的口语前缀/语气词。只在做覆盖率时剥掉，不改索引里的原文。
_LEAD = ("请问", "想问一下", "想问", "问一下", "你还记得", "记得不", "还记得", "你知道", "帮我查下", "帮我查", "查一下")

# 口语里爱插的填充词，整句任何位置出现都剥掉。
# 起因（单测抓到的）：问法写「我身体有什么毛病」，主人问「我身体到底有什么毛病啊」——
# 插了「到底」就把「整段包含」这一档打断，只剩二元组覆盖率 0.71 < 0.75，掉到不认。
# 这类词是语气不是信息，剥掉不影响谁该被答。
_FILL = ("到底", "究竟", "其实", "就是", "一下子", "一下子", "来着", "呀", "啊", "吧", "呢", "嘛", "哦", "嗯")


@lru_cache(maxsize=16384)
def norm(s: str) -> str:
    """去标点空白、转小写。中文不分词——这一层要的就是「字面原样」。

    2026-12-14：加 lru_cache。一次检索要对 875 条问法各算一遍 norm+grams，
    同一批字符串每次都是同样的结果，纯算力白烧（cProfile 里 re.sub 走了 3.2 万次）。
    字符串不可变，缓存返回共用对象没有副作用。
    """
    return _PUNCT.sub("", (s or "").lower())


def grams(s: str) -> set[str]:
    """字符二元组。中文没有词边界，二元组是最便宜也最稳的相似度单位。"""
    t = norm(s)
    if len(t) < 2:
        return {t} if t else set()
    return {t[i:i + 2] for i in range(len(t) - 1)}


def coverage(phrase: str, q: str) -> float:
    """问法里的字，被问句覆盖了多少（0~1）。分母是问法，所以问句再长也不虚。"""
    g = grams(phrase)
    if not g:
        return 0.0
    return len(g & grams(q)) / len(g)


def strip_lead(q: str) -> str:
    t = norm(q)
    for p in _LEAD:
        if t.startswith(p) and len(t) > len(p) + 1:
            t = t[len(p):]
            break
    for p in _FILL:
        if p in t and len(t) > len(p) + 2:
            t = t.replace(p, "")
    return t


def score(phrase: str, q: str, cov: float = 0.75, min_len: int = 3) -> int:
    """单条问法与问句的匹配档位（3/2/1/0），语义见模块 docstring。"""
    p = norm(phrase)
    if len(p) < min_len:
        return 0
    qs = strip_lead(q)
    if not qs:
        return 0
    if p == qs:
        return 3
    # 「我今年多大了」vs 问法「我今年多大」：问句多尾巴，按包含算第 2 档
    if p in qs or (len(qs) >= min_len and qs in p):
        return 2
    if coverage(p, qs) >= cov:
        return 1
    return 0


def best(q: str, rows: list[tuple[str, str]], cov: float = 0.75, cap: int = 40) -> list[tuple[str, int]]:
    """对一张 (mid, phrase) 表打分，返回 [(mid, 档位)]，档位高的在前、同档按出现顺序。

    表很小（只有自己声明过问法的记忆才有行），所以每轮全扫，不做倒排。
    """
    # 2026-12-14 性能：原写法在循环里调 score(phrase, q)，于是 strip_lead(q)
    # 与 grams(q) 被重算 875 遍（实测单次 13.5~24.5ms，8 个真实问句里 7 个零命中）。
    # 问句一侧只与 q 有关，提到循环外算一次；档位判定逐条照抄 score()，结果逐位不变。
    top: dict[str, int] = {}
    qs = strip_lead(q)
    if not qs:
        return []
    _nq = len(qs)
    _qg = grams(qs)
    for mid, phrase in rows:
        p = norm(phrase)
        if len(p) < 3:
            continue
        if p == qs:
            sc_v = 3
        elif p in qs or (_nq >= 3 and qs in p):
            sc_v = 2
        else:
            _pg = grams(p)
            sc_v = 1 if (_pg and len(_pg & _qg) / len(_pg) >= cov) else 0
        if sc_v and sc_v > top.get(mid, 0):
            top[mid] = sc_v
    out = sorted(top.items(), key=lambda x: (-x[1],))
    ids = [m for m, _ in out]
    return [(m, top[m]) for m in ids[:cap]]


# ---------------------------------------------------------------- 问法合法性（2026-12-14）
# 写入路径和回填脚本都要用这一把尺子。原来只有 scripts/backfill_alias.py 里有过滤，
# 写入路径直接把 `_declared_questions` 的结果灌进 mem_alias —— 于是「**Q58 从…**」
# 「875 条问法逐条调 score(phrase」这类正文切片天天在新增。这类片段永远对不上用户的问句，
# 却会占满 alias 通道的 hard 档（那一档有分数下限，等于把错误记忆顶到第一）。
_BAD_CHARS = "。！？：；（）【】〈〉《》\n\t…、“”‘’「」『』*()[]{}<>\"',、/\\|#&%$@+=_"
_ALLOW_EXTRA = set("？? -")


def plausible_phrase(phrase: str) -> bool:
    """问法要像"一句能问出口的话"，不能是正文切片。"""
    s = (phrase or "").strip()
    if not (2 <= len(s) <= 24):
        return False
    for ch in s:
        if ch in _ALLOW_EXTRA:
            continue
        if ch in _BAD_CHARS:
            return False
        if not ("\u4e00" <= ch <= "\u9fa5") and not (ch.isascii() and (ch.isalnum() or ch == " ")):
            return False
    return True
