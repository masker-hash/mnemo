"""事实层（P1-B，2026-11-24）

问题：`内存多大`、`打鼾厉害吗`、`备份策略是什么` 这类问题的答案是键值，
却混在 2699 字的画像/方案文档里，向量再强也只能靠运气。

做法：
- profile 表存 subject / attr / value / unit / valid_from / source_id
- alias 表 + 内置别名把口语对上规范名（存文件那台机器 → nas、打呼噜 → 打鼾）
- 检索时按 attr / subject / 别名匹配，命中的事实**把它的来源记忆顶到结果头部**
  （图形: 让"画像"这条长条目靠一条精确事实被召回来）
"""
from __future__ import annotations

import datetime
import json
import logging
import os
import re
from functools import lru_cache
import sqlite3
import time
import uuid
from typing import Any

from .config import data_root
from .db import now_iso
from .ratelimit import RateLimited, guard

log = logging.getLogger(__name__)


def persona_names() -> tuple[str, ...]:
    """主人给助手起的人格名（data/persona_names.txt，一行一个）。

    2026-12-11（S16）：原来这里写死了作者自用的名字，开源版换个人格名就得改代码。
    读不到文件就是空元组，逻辑与"没有别名"时完全一致。
    """
    p = os.path.join(data_root(), "persona_names.txt")
    try:
        names = [x.strip() for x in open(p, encoding="utf-8") if x.strip() and not x.strip().startswith("#")]
        return tuple(names)
    except OSError:
        return ()

# ---------------------------------------------------------------- 内置别名
BUILTIN_ALIAS: dict[str, str] = {
    # NAS 的各种叫法
    "存文件那台机器": "nas", "存文件的机器": "nas", "存文件机器": "nas",
    "那台机器": "nas", "文件服务器": "nas", "文件机": "nas",
    "黑群": "nas", "群晖": "nas", "威联通": "nas", "qnap": "nas",
    "ts-453b": "nas", "ts-x53b": "nas", "453b": "nas",
    # 身体 / 睡眠
    "打呼噜": "打鼾", "呼噜": "打鼾", "鼻鼾": "打鼾", "鼾声": "打鼾",
    # 密码
    "密码管理器": "keepass", "密码本": "keepass", "密码库": "keepass",
    "密马管理器": "keepass", "密马": "keepass",
    # 主机 / 硬件
    "台式机": "pc", "电脑": "pc", "主机": "pc", "本机": "pc",
    "显卡": "gpu", "7900xtx": "gpu",
    "那台电脑": "pc",
    # 2026-12-01（本轮）：第一人称「我」→ 主体「用户」。
    # 为什么要走别名而不是只补 token：lookup 里主体「用户」属于泛称，命中只给 0.5，
    # 加上属性精确 3.5 才 4.0，够不到 5.5 的强命中门槛；别名命中给 3.0，3.5+3.0=6.5 才拼得上。
    # 起因见 _query_tokens 里的注释（档案里有「用户·职业/居住地/打鼾」，问句却命中不了）。
    # 风险已核：主体「用户」下的属性都是明确命名的（职业/居住地/打鼾/抖音号…），
    # 单靠属性名撞车的机会很低，实测尺子不掉分（见台账第 73 节）。
    "我": "用户",
    # 2026-12-01（本轮）：这里本来加过 "cpu": "pccpu"，实测有害，已撤。
    # 别名命中是 +3.0，直接主体命中只有 +2.0，于是「NAS 的 CPU 什么型号」里
    # PC CPU 拿 3.5+3.0=6.5，NAS（主体 nas 直接命中 2.0）只有 5.5，被第一梯队
    # （best-0.4）筛掉，答成"NAS 用 i5-12490F"。改由 _query_tokens 按问句里
    # 有没有机器名来消歧，见下面的 "cpu型号"/"pccpu" 规则。
    # 备份
    "备分": "备份", "备份机": "备份", "灾备": "备份",
    # 称呼
    "主人": "用户", "本人": "用户", "我自己": "用户",
}

# 属性同义词（只在 profile 匹配里用，不进检索通道）
ATTR_SYNONYMS: list[list[str]] = [
    ["备份方案", "备份策略", "备份方式", "同步方案", "同步策略", "备份计划"],
    ["内存", "内存容量", "内存大小", "ram", "物理内存"],
    ["打鼾", "鼾声", "呼吸暂停", "睡眠呼吸"],
    ["功率", "额定功率", "热负荷"],
    ["价格", "报价", "预算", "费用", "单价"],
    ["型号", "型号规格", "规格"],
    ["尺寸", "面积", "长宽", "开间"],
    ["端口", "port", "监听端口"],
    ["数量", "个数", "条数"],
]

# 口语问法 → 属性名（只在 profile 匹配里用；不写进检索通道）
QUERY_HINTS: dict[str, str] = {
    "多高": "身高", "身高多少": "身高",
    "多重": "体重", "体重多少": "体重",
    "几岁": "年龄", "多大年纪": "年龄",
    # 2026-12-03：实测「我今年多大」在事实层 0 命中，答成"他希望助手有建议直接告诉他"。
    # "多大"两个字太泛（"内存多大"另有所指），只能整串匹配，不能只塞"多大"。
    "今年多大": "年龄", "我多大": "年龄", "多大岁数": "年龄", "多大了": "年龄",
    "多大年龄": "年龄",
    "干什么的": "职业", "做什么工作": "职业", "什么职业": "职业", "干什么工作": "职业",
    "几个孩子": "子女", "几个娃": "子女",
    # 账号类口语：属性名本身（手机号/微信号）能直接命中，这里只补不含属性名的说法。
    "电话号码": "手机号", "电话多少": "手机号", "手机多少": "手机号",
    "微信多少": "微信号", "微信几号": "微信号",
    "住哪": "居住地", "住在哪": "居住地", "哪里住": "居住地",
    "版本": "型号", "什么版本": "型号",
    # 2026-12-01：原来这里写的是 "显存": "内存"，把两件事混成一件。
    # 后果一：问「显卡显存多少」时，"内存" 一并拼进匹配文本，PC 的 16GB 内存
    #         和显卡的 12GB 显存抢同一批命中；
    # 后果二：库里长出一条「显卡·内存 = 12 GB」——属性挂错，实际是显存。
    # 显存（VRAM，显卡自己的显存颗粒）和内存（RAM，主板插条）是两个部件，各归各位。
    # "显存" 本身已是规范属性名，不需要再映射；补两个主人常用的口语说法。
    "几g": "显存", "多少g": "显存",
    "内存多大": "内存",
    "额度": "数量",
    # 2026-12-01：这里塞的不一定都是属性名，也可以是主体名 —— _query_tokens 只是把
    # 规范名拼进匹配文本。主人平时说「记忆库」，库里存的是「mnemo」，两个词不沾边，
    # 于是「记忆库怎么备份的，保留多久」在事实层 0 命中，而答案就在
    # mnemo·备份方案=近14天逐日+每月1日月快照+独立镜像保留3份 那一行。
    "记忆库": "mnemo",
}

_WS = re.compile(r"[\s_\-—:：,，.。、]+")

# 2026-11-30：这几个属性词太泛，单靠它命中说明不了"问的就是这条"。
# 库里有端口的东西一抓一把（Motrix 16800 / Magpie 3425 / mnemo 7788 / obapi 9335），
# 日期和数量同理。它们只在主体也命中时才有意义，见 lookup()。
_GENERIC_ATTRS = {"端口", "日期", "数量", "问题", "品牌"}
# 2026-12-05（W3/B-224）：先只补「品牌」。实测问「灶具是什么牌子」，库里没有 subject=灶具，
# 但 attr=品牌 的 12 条（显卡 AMD / ego lite / 点读笔 / NAS）靠 attr 精确命中各拿 3.5，
# 集体越过门槛，把"显卡品牌 AMD"顶成答案。品牌和端口一样，只有主体也对上才有意义。
# 「型号」是条件档（2026-12-05 W3/B-226）：固定权重做不到——
# 全泛化(1.8) 会让「点读笔型号」的 A8S 被同题「规格 32G」挤出第一梯队（只留 best−0.4）；
# 全强档(3.5) 又会让「菲斯曼锅炉型号」被 NAS/PC 的型号事实顶走（库里没有菲斯曼主体）。
# 所以改成：主体也对上才给 3.5，主体不中只给 1.8（单独 1.8 够不到门槛 3.0）。
_COND_ATTRS = {"型号", "规格"}
# 2026-12-05（W4/B-227）：问「型号/品牌/规格」时，联系方式类属性一律不进候选。
# 病灶：问「手机什么型号」，档案层曾把「用户·微信号 zzgg008」按属性精确 3.5 算进候选，
# 主体「用户」是泛称只给 0.5，合计 4.0 过 min_score 3.0 就被当答案。属性档（型号/规格）
# 只解决"分多少档"，管不了"联系方式能不能当型号答"，所以要在属性层直接拦。
# 与 _COND_ATTRS 同一套思路：不改分值，改"进不进候选"——降权会被第一梯队(best-0.4)截断吃掉整行。
_ATTR_CONTACT = {
    "手机号", "手机号码", "手机", "电话", "联系方式", "座机", "电话号码",
    "微信号", "微信名", "微信", "抖音号", "抖音", "邮箱", "邮箱地址", "邮件",
}
# 什么算"在问规格"：问句里出现这些词就认为要的是型号/品牌/规格类答案。
# 「版本」是 QUERY_HINTS 里已映射到「型号」的口语说法，一并算进来。
_SPEC_WORDS = ("型号", "规格", "品牌", "牌子", "版本")
# 2026-12-01：把「问题」也归进泛词。它和白名单里的身份脱钩了（见下面 _ATTR_MISC 的注释），
# 但库里还躺着 7 条已有效的旧事实，不挡的话只要问句里出现"问题"两个字，这几条又会被
# 当成强信号顶上来 —— 和当初 Q33 被「用户·晨起口干口苦」抢位是同一个病。

# 2026-12-01：主体名里的泛称也一并不算线索。
# 实测病灶（尺子 Q33「哪些操作你必须停下来让我自己点」）：问句里的「我自己」被
# BUILTIN_ALIAS 规范成「用户」，于是库里所有 subject=用户 的事实一起 +3.0，
# 正好卡过 min_score=3.0 这道门槛，批量放行；再按属性名长度排下来，
# 「用户·晨起口干口苦」排到最前，被 _profile_prepend 用 top*1.05 顶成第 1 名，
# 把真正三通道命中的「铁律·界面分工」（sim=0.5455）压到第 3。
# 「用户/主人」是主人自己的代称，几乎任何一句「我/你/自己」都能撞上，没有区分度，
# 和端口/日期/数量同一类。命中只当极弱信号（0.5），必须属性也沾题才够分。
_GENERIC_SUBJECTS = {"用户", "主人"}


@lru_cache(maxsize=16384)
def norm(text: str) -> str:
    # 2026-12-14：加 lru_cache。画像匹配每轮对同一批属性名反复归一化，
    # 实测单次检索 2954 次调用，输入集合很小，命中率接近 100%。
    return _WS.sub("", (text or "").strip().lower())


# 2026-12-04：档案直查的口语补词，单点定义。
# profile.lookup 自带一套映射（职业/居住地/打鼾/口干/医保），但「作业」「哪款」
# 「喝多少酒」「哪住」这几类它不认，20 题实测全部 0 命中。
# 只给「直查」这一路补，不动 lookup 本身：lookup 是 _profile_prepend 的置顶依据，
# 全局改会连带动到尺子盯着的置顶路径。
# 原先只在 inject.py 内部有这一份；search 也要用（否则直接调 /v1/search 的
# 客户端——只读 MCP、面板、persona——永远拿不到 profile 事实），故上提到这里。
_DIRECT_HINTS = (
    (("作业",), ("数学作业",)),
    (("哪款", "什么型号", "啥型号"), ("型号",)),
    (("喝多少酒", "喝酒", "酒量", "戒酒"), ("饮酒",)),
    (("住哪", "哪住", "哪儿住", "住在", "哪个小区"), ("居住地",)),
    (("多重", "几斤", "多少斤"), ("体重",)),
)


def direct_hint(q: str) -> str:
    """问句里没有属性词时补一个，专供档案直查。返回带前导空格的串。"""
    if not q:
        return ""
    s = q.lower()
    add: list[str] = []
    for terms, words in _DIRECT_HINTS:
        if any(t in s for t in terms):
            add.extend(words)
    # 「多大」歧义大：问内存/容量/体积时绝不能补「年龄」，否则「电脑内存多大」
    # 会把「用户·年龄 49 岁」顶到注入第一行。
    if ("多大" in s or "几岁" in s) and not any(
            t in s for t in ("内存", "容量", "硬盘", "体积", "屏幕",
                             "盘", "空间", "占用", "卷")):
        add.append("年龄")
    return (" " + " ".join(add)) if add else ""


# 2026-12-06（T-1205-178）：档案直查的「问句类型」闸。
# 病灶：direct_facts 只保证关键词匹配够强，不判断问句是在问属性还是在问决策。
# 「以后 NAS 出问题优先用什么方式处理」匹配到档案项「NAS · 问题」，
# 于是把 NAS 出过的故障列一遍，无条件插到 results[0] 给满分 1.0，
# 把真答案「铁律·NAS 优先 SSH」压到第 5。
# 实测 63 题里直查顶到第 1 的有 29 题，27 题对、2 题错（Q56 优先、Q72 要不要）。
# 所以不动机制，只加两个词的闸 —— 别的词一律不拦：
#   「怎么办」不能拦：Q38「外网打不开的时候怎么办」正是靠直查答对的。
_DECISION_Q = ("优先", "要不要")


def _is_decision_q(q: str) -> bool:
    s = q or ""
    return any(t in s for t in _DECISION_Q)


def direct_facts(db, query: str, limit: int = 4, min_score: float = 3.5,
                 min_conf: float = 0.72, mark_below_conf: float = 0.85) -> list[str]:
    """档案直查：按问句精确匹配结构化事实，返回可直接拼进上下文的行。

    与 lookup 的区别：lookup 是 _profile_prepend 的置顶依据，只给"已召回的源记忆"
    挂事实；这里直接产出独立文本行，不依赖任何记忆被召回。

    置信度分层（与 inject 的口径一致）：
      < min_conf          直接丢掉（模型随口抽的值放在最贵位置代价最大）
      < mark_below_conf   保留但尾巴标「自动抽取待核」

    2026-12-04（W1-#081）：待核尾巴只加给 source_kind='extract'。
    病灶：manual 手工录入的行默认置信 0.8，也低于 0.85，被误标成「自动抽取待核」，
    可它恰恰是人手写的，标成"机器猜的"正好说反。本轮实测 manual 0.8 共 11 条
    （clashverge 7897、torch 2.14.0+rocm10.1.0、motrix 16800 等全是实读值），全部误标。
    extract 侧仍按置信判，但 66 条本轮逐条核过忠实性、已统一提到 0.9，实际不再触发。
    """
    return [d["line"] for d in direct_facts_detail(
        db, query, limit=limit, min_score=min_score,
        min_conf=min_conf, mark_below_conf=mark_below_conf)]


def direct_facts_detail(db, query: str, limit: int = 4, min_score: float = 3.5,
                        min_conf: float = 0.72, mark_below_conf: float = 0.85) -> list[dict[str, Any]]:
    """同 direct_facts，但把每条事实的「来源记忆 id」一并带出来（2026-12-06 T-230）。

    为什么要带 id：档案直查给出去的是一条合成行，原先 id 恒为空字符串。内容是对的，
    但下游全落不到真记忆上——反馈回传落不了、调权算不到、「60 题命中」判不了。
    实测同一批 63 题：不带直查 62/63 命中，带直查只有 35/63，差出来的不是答错，
    而是那条合成行的 id 为空，评测只能判「没命中」。
    带上 source_id 以后这条路才可被量化、可被回传，客户端点「这条有用」也有落点。
    """
    if _is_decision_q(query):
        return []
    try:
        facts = lookup(db, (query or "") + direct_hint(query or ""),
                       limit=limit, min_score=min_score)
    except Exception:  # noqa: BLE001
        return []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for f in facts:
        ln = (f.get("line") or "").strip()
        if not ln:
            continue
        cf = float(f.get("confidence") or 0)
        if cf < min_conf:
            continue
        if cf < mark_below_conf and (f.get("source_kind") or "") == "extract":
            ln = ln + " · 自动抽取待核"
        if ln in seen:
            continue
        seen.add(ln)
        out.append({
            "line": ln,
            "source_id": (f.get("source_id") or ""),
            "score": float(f.get("_score") or 0),
            "confidence": cf,
        })
    return out


def _load_aliases(db) -> dict[str, str]:
    out = dict(BUILTIN_ALIAS)
    try:
        for row in db.q("SELECT term, canonical FROM alias"):
            out[norm(row["term"])] = norm(row["canonical"]) or row["canonical"]
    except Exception:
        pass
    return out


def _query_tokens(db, query: str) -> str:
    """把 query 里的口语别名换成规范名，返回拼接后的匹配文本。"""
    q = norm(query)
    aliases = _load_aliases(db)
    extra = [canon for term, canon in aliases.items() if term and term in q]
    # 属性同义词：命中任意一个，就把同组其它说法也视作命中
    for group in ATTR_SYNONYMS:
        keys = [norm(x) for x in group]
        if any(k in q for k in keys):
            extra.append(" ".join(keys))
    # 口语问法（多高/几岁/住哪/版本）→ 属性名
    for term, canon in QUERY_HINTS.items():
        if term in q:
            extra.append(canon)
    # 2026-12-01（本轮）：CPU 问法的歧义消解。
    # 库里 CPU 有两种存法：「PC CPU · 型号 = i5-12490F」（主体 pccpu、属性"型号"）和
    # 「NAS · CPU型号 = Celeron J3455」（主体 nas、属性复合词"CPU型号"）。
    # 按问句里有没有机器名分两路：
    #   带机器名（NAS/群晖/威联通/qnap）→ 补 "cpu型号"，让 NAS 那条属性精确命中
    #   不带机器名 → 补 "pccpu" + "型号"（2026-12-04 修：只补主体 pccpu 只得 2.0，
    #   与「电脑→pc」的 2.0 平手后按 attr_key 长度排，会被「磁盘总计」压掉，必须同时给属性词）
    # 两路都不往 BUILTIN_ALIAS 里塞 cpu→pccpu：别名命中 +3.0 会压过 NAS 的 +2.0，
    # 导致"问 NAS 答本机"（实测过，见 BUILTIN_ALIAS 里的注释）。
    if "cpu" in q or "处理器" in q:
        has_machine = any(t in q for t in ("nas", "群晖", "威联通", "qnap"))
        extra.append("cpu型号" if has_machine else "pccpu 型号")
    # 2026-12-01（本轮）：第一人称问句 → 主体「用户」+ 具体属性。
    # 起因：档案里其实有「用户 · 职业 = 室内设计师」「用户 · 居住地 = 某某市某某区」
    # 「用户 · 打鼾 = 严重」「用户 · 晨起口干口苦 = 有」，但问「我是干什么的 住哪儿」
    # 时问句里一个属性词都没有，lookup 完全命中不了，档案层白有数据。
    # 补主体「用户」+2.0、属性精确 +3.5 = 5.5，正好够 5.5 的强命中门槛。
    # 只在问句命中对应口语词时才补，不放进 BUILTIN_ALIAS（单字「我」当别名会污染所有问句）。
    # 2026-12-04（W1-#087）：裸问「内存多大」——句子里一个主体词都没有，
    # PC / NAS / homefile-ro / asr容器 / 图库 五条「内存」全部靠 attr 精确命中
    # 并列 3.85（3.5 精确 + 0.35 显式词），PC 拿不到任何主体分，最后按
    # confidence 排，NAS 0.95 压过 PC 0.9，于是「内存多大」答成 NAS 10GB。
    # 人单说"内存"指自己这台机器。只在这个条件下补 pc，问句里出现别的
    # 主体词（NAS / 服务器 / 显卡 / 图库 …）一律不补，交给它们自己争。
    if ("内存" in q or "ram" in q) and not any(t in q for t in
            ("nas", "服务器", "电脑", "pc", "本机", "主机", "台式", "显卡",
             "显存", "手机", "图库", "容器")):
        extra.append("pc")
    # 2026-12-04（W1-#090）：问「我有什么规矩」一条都查不到。
    # 五条规矩挂在五个不同 attr 名下（写进记忆/只读门/后台任务/外网/小游戏），
    # 人不会记得住这五个名字，只会说"规矩"。原来 tokens 里只有"规矩"两字，
    # attr 一个都对不上，主体"用户"又只值 0.5，合计 0.5 或 1.5，都够不到 3.0。
    # 加两个排除：
    #   ① 问句里已经点名某个具体规矩（"写进记忆的规矩"）→ 不追加，否则一条变五条稀释
    #   ② 问句里已经点名别的主体（"孩子有什么规矩"）→ 不追加，否则拿主人的规矩答别人
    if ("规矩" in q or "约定" in q) and not any(a in q for a in
            ("写进记忆", "只读门", "后台任务", "外网", "小游戏")) and not any(
            t in q for t in ("孩子", "儿子", "老婆", "nas", "图库", "电脑") + persona_names()):
        extra.append("写进记忆 只读门 后台任务 外网 小游戏")
    if "我" in q:
        extra.append("用户")
    for terms, attr in (
        (("干什么的", "做什么工作", "什么工作", "职业是"), "职业"),
        (("住哪", "住哪里", "住在哪", "家在", "哪儿住"), "居住地"),
        (("打呼噜", "打鼾", "鼾声"), "打鼾"),
        (("口干", "嘴干", "嘴巴干", "口苦"), "晨起口干口苦"),
        (("身体", "毛病", "什么病", "哪里不舒服"), "身体"),
        (("外网打不开", "外网上不去", "翻不出去"), "外网"),
        (("有没有社保", "社保", "医保"), "医保"),
    ):
        if any(t in q for t in terms):
            extra.append(attr)
    return q + " " + " ".join(extra)


def lookup(db, query: str, limit: int = 6, min_score: float = 3.0) -> list[dict[str, Any]]:
    """按 query 找事实行。返回按匹配分降序的 profile 行 + 一句人话。

    2026-11-30（尺子 Q12 失分）：给「通用属性」单独降权。
    「DSH 网关监听端口」问的是网关端口，但库里「端口」这个属性到处都是
    （Motrix 16800、Magpie 3425、mnemo 7788、obapi 9335……），
    原来 attr 精确命中一律 +3.5，于是一条「Motrix · 端口 16800」（语义相似度 0.000）
    靠这一个词就把正确答案顶到第 4。实测 Q12 第 1 名 sim=0.0、score 却是全场最高。
    现在通用属性只给 1.8，必须主体也一起对上（+2.0~3.0）才够 min_score。
    """
    if not query:
        return []
    q0 = norm(query)
    aliases = _load_aliases(db)
    alias_hit = {canon for term, canon in aliases.items() if term and term in q0}
    q = _query_tokens(db, query)
    _ask_spec = any(w in q0 for w in _SPEC_WORDS)
    rows = db.q("SELECT * FROM profile WHERE COALESCE(valid_to, '') = ''")
    hits: list[tuple[float, dict[str, Any]]] = []
    for row in rows:
        score = 0.0
        attr_key = row["attr_key"] or ""
        # 2026-12-05（W4/B-227）：问规格不问联系方式 —— 整行不进候选（不是降权）。
        if _ask_spec and attr_key in _ATTR_CONTACT:
            continue
        subject_key = row["subject_key"] or ""
        # 2026-12-04（W1-#086）：问句里"人自己说出"的属性词，比同义词展开来的更可信。
        # 病灶：问「点读笔型号」，attr_key 精确命中两条 —— 型号(A8S) 和 规格(32G) ——
        # 都是 3.5，主体都是 3.0，同分同长度同信度，落到 updated_at 升序，旧的规格赢。
        # 但人明明说了"型号"，规格只是 ATTR_SYNONYMS 把 ['型号','型号规格','规格']
        # 当同义词连带展开进来的（而且 tokens 里 "型号规格" 这个超串还含 "规格"）。
        # 只加 0.35：低于第一梯队截断阈值 0.4，只改顺序、不新增也不剔除候选。
        if attr_key and attr_key in q0:
            score += 0.35
        if attr_key and attr_key in q:
            # 通用属性（端口/日期/数量）单独命中不算线索，只当弱信号；
            # 中间档（型号）单独命中也不够门槛，但主体一对上就压过同义属性。
            if attr_key in _COND_ATTRS:
                # 条件档：主体也命中才给满档，否则按泛词处理
                score += 3.5 if (subject_key and subject_key in q) else 1.8
            elif attr_key in _GENERIC_ATTRS:
                score += 1.8
            else:
                score += 3.5
        elif attr_key:
            # 属性词被部分命中（"备份方案" vs "备份策略"靠同义词已覆盖，这里兜 2 字前缀）
            # 中文片段每命中一个累加 1.0（保持原语义，勿改成只加一次：N02 会掉）
            partial = 0.0
            for tok in re.findall(r"[\u4e00-\u9fa5]{2,}", attr_key):
                if tok in q:
                    partial += 1.0
                elif tok[:2] in q:
                    # 2026-12-01：连续中文被 regex 切成整串（"备份方案" 是一个 token），
                    # 整串不中就等于零命中 —— 主人问「怎么备份的」，属性名却是「备份方案」，
                    # 明明同一个意思却对不上。补一条首二字兜底，权重仍只算 1.0，
                    # 单靠它不够 min_score，必须主体也一起对上（+2.0）才成立。
                    partial += 1.0
            if partial == 0.0:
                # 2026-12-01 补：中文一个都不中时，用属性名里的英文/数字片段再兜一次。
                # 「cpu型号」被中文规则切空，问「NAS 什么 CPU」时原本整条 attr 对不上，
                # 只剩主体 +2.0，够不到 min_score 3.0。
                for tok in re.findall(r"[A-Za-z0-9][A-Za-z0-9_.\-]{1,}", attr_key):
                    if tok.lower() in q.lower():
                        partial = 1.0
                        break
            score += partial
        if subject_key and subject_key in q:
            if subject_key in _GENERIC_SUBJECTS:
                # 泛称主体只说明"问的是主人自己"，不指向具体哪一条事实，给极弱分
                score += 0.5
            else:
                score += 3.0 if subject_key in alias_hit else 2.0
        val = row["value"] or ""
        # 2026-12-03：值等于主体名的「自指事实」不给定位分。
        # 病灶：Q84「她的人设怎么成长」，事实「她 · 昵称 = 她」值自指、
        # 属性词一个都没沾，靠 subject 2.0 + value 1.5 凑到 3.5，conf 0.95 直接置顶，
        # 而置顶分是 top*1.05 —— 它永远比当前第一名高 5%，乘数怎么调都追不上。
        # 这类事实没有任何定位信息（名字就叫名字），同源的「她 · 昵称 = 7654321」
        # 反而只有 2.0 分、够不到门槛，说明问题出在"自指也算命中"这一步。
        _self_ref = bool(subject_key) and norm(val) == norm(subject_key)
        if val and not _self_ref and norm(val) and norm(val) in q:
            # 2026-12-03：账号类号码命中要给足分。
            # 病灶：问「31900000000 是谁的」，主体和属性词一个都不在句子里，
            # 只有号码本身在场；原来固定 +1.5 够不到 min_score 3.0，
            # 整条事实被丢掉，召回只能返回含相近数字的无关 note。
            # 号码是唯一标识，问到号码就等于问到那个人。
            # 门槛设 5 位，避免「76」「49」这类短值（体重/年龄）在长句里误撞。
            _v = norm(val)
            # 2026-12-03 补：昵称这类值（Lisa / 面具 / 她）也要能靠"值本身"定位。
            # 但不能一刀切放宽 —— 中文昵称「她」两个字在很多问句里都会出现，
            # 给高分会把账号昵称条顶到所有含"她"的查询上面，反而污染抖音/QQ 的分流。
            # 所以只对「纯字母数字」的值放宽到 3 位（Lisa、abc123456、7654321），
            # 中文值维持 1.5，靠"属性名 + 主体"去命中。
            _code_like = re.fullmatch(r"[a-z0-9_.\-]+", _v) is not None
            if attr_key in _ATTR_ACCOUNT and (_code_like and len(_v) >= 3 or len(_v) >= 5):
                score += 3.5
            else:
                score += 1.5
        if score >= min_score:
            # 2026-12-01：把分带出去。_profile_prepend 要根据"命中强度"分级放置信度门槛
            # （主体精确 + 属性精确 = 5.5 以上才算强命中），不带分就分不出来。
            d = dict(row)
            d["_score"] = score
            hits.append((score, d))
    # 2026-12-01：同分时属性名更具体的优先（"抖音资料" 应压过 "年龄"）。
    # 本轮再加两级：属性能告诉你"属性的可信度"，最后才看新旧。
    # 实测病灶：「CPU 是什么型号」六条并列 3.5（dsh-soul-md / torchvision / HIP /
    # TubaWinUi3 / dsh-magpie-connect / PC CPU），四条 attr_key 都是"型号"、长度相同，
    # 只能靠 updated_at 排，结果正确那条 conf=0.99 的「PC CPU·型号 = i5-12490F」垫底。
    # 属性名长度相同说明"具体程度一样"，这时候该信置信度，不该信谁存得晚。
    hits.sort(key=lambda x: (-x[0], -len(x[1]["attr_key"] or ""),
                             -float(x[1].get("confidence") or 0), x[1]["updated_at"]))
    # 只保留"第一梯队"：属性精确命中(3.5) 不该和"只是主体对上"(3.0) 混在一起双前置，
    # 否则"内存多大"会把备份方案也顶上去当第二条。
    best = hits[0][0] if hits else 0.0
    hits = [(s, r) for s, r in hits if s >= best - 0.4]
    out = []
    for _, row in hits[:limit]:
        line = format_fact(row)
        row["line"] = line
        out.append(row)
    return out


def format_fact(row: dict[str, Any]) -> str:
    unit = row.get("unit") or ""
    val = f"{row.get('value') or ''}{unit}"
    # 2026-12-01：原来只取 valid_from（首次写入那天）。但同值刷新只更新 updated_at、
    # 不动 valid_from，于是一条被反复确认过的事实，显示的时间永远停在最初那次。
    # 实测 139 条有效事实里 55 条显示的时间比实际旧，中位旧 5 天、48 条旧超过 3 天。
    # 「会过期的状态」这类事实最怕这个——用户看到「（2026-11-25 记录）」就以为是旧值。
    # 改成取两者中较晚的一天：被重新确认过就显示最近确认日，新写入时两者相等不影响。
    _vf = (row.get("valid_from") or "")[:10]
    _up = (row.get("updated_at") or "")[:10]
    when = max(_vf, _up) if _vf else _up
    parts = [row.get("subject") or "", f"{row.get('attr') or ''} {val}".strip()]
    text = " · ".join([p for p in parts if p])
    if when:
        text += f"（{when} 记录）"
    return text


def _key(text: str) -> str:
    a = norm(text)
    aliases = BUILTIN_ALIAS
    for term, canon in aliases.items():
        if term and term in a:
            return canon
    return a


# 允许入库的属性（写入侧质量门）：LLM 会编出"日期/尺寸=470 行"这类没检索价值的键，
# 属性不在白名单直接丢；要扩就改这里，别在抽取后临时打补丁。
# 2026-12-01：删掉"参数""数量"两个属性，实测回放 41 条"参数"、18 条"数量"存量，
# 绝大多数是配置常量（CREDIT_TTL=3_600_000、rrf_k=5、RATE_LIMIT）和会过期的计数
# （白板 1536 条、新建记录 263 条），成事实即过期，还会把"这玩意儿多少"类问法
# 引到错的数值上。真需要的少数（NAS 的 IP、备份用哪块盘）另有属性或正文可查。
#
# 2026-12-01（第二次）：分组扩充。病灶是原来白名单只有硬件参数和软件品类 22 个，
# 而库里 40 条「白名单外」的有效事实里 38 条是人工补录的 —— 年龄/身高/体重/血压/
# 血糖/职业/居住地/配偶/子女/姓名/生日/医保/吸烟/饮酒/老花眼/住房面积/CPU型号/
# 显存/只读端口，一条都不是模型抽的。也就是说这些信息以前只能靠人手写，
# 以后新说的同类信息会被质量门直接丢掉。
# 分组不只是为了好读：_fact_ok 按组套不同约束（个人档案类只认人当主体）。
_ATTR_HARDWARE = {
    "品牌", "型号", "规格", "价格", "尺寸", "端口",
    "功率", "内存", "版本", "显存", "CPU型号", "只读端口", "IP",
}
_ATTR_SOFTWARE = {
    "输入法", "浏览器", "下载工具", "密码管理器", "看图软件",
    "截图工具", "文件搜索", "终端", "编辑器",
}
_ATTR_PERSON = {
    "年龄", "身高", "体重", "性别", "生日", "职业", "居住地", "出生地", "学历",
}
_ATTR_HEALTH = {
    "血压", "血糖", "血型", "过敏", "慢性病", "用药", "打鼾", "老花眼", "吸烟", "饮酒",
}
_ATTR_FAMILY = {
    # 2026-12-01：没有「家庭住址」。实测拿"住在某某市某某区，家里是90平米的小房子"
    # 去抽，模型抽出 用户·家庭住址 = 90平米的小房子 —— 把面积当了地址。
    # 已有「居住地」够用；具体门牌是隐私，本来也不该自动抽。
    "配偶", "子女", "姓名", "学校阶段",
}
_ATTR_ACCOUNT = {
    "微信名", "微信号", "抖音号", "QQ号", "QQ昵称", "手机号",
}
_ATTR_MISC = {"城市", "备份方案"}

# 2026-12-04（扩白名单）：定向测试证明抽取器是准的（抽到 19 条 18 条对），
# 漏抽全集中在表里根本没有的领域。补四类，都是"能一对一回答一句话"的属性。
# 车：实测「我新买的车是大众途观L」「车牌是京A12345」「车险2027年3月到期」全漏。
_ATTR_VEHICLE = {"车型", "车牌", "购车年份", "保险到期", "排量"}
# 客户与项目：实测「客户王总预算35万」「设计费按80一平」「工期45天」全漏。
# 注意不收"客户"本身当属性 —— 主体才是客户，属性是预算/工期。
_ATTR_WORK = {"预算", "工期", "设计费", "单价", "报价"}
# 空间：实测「我家房子150平」「工作室30平方」全漏。
# 这类属性的主体必须是物体（房子/工作室/店），绝不能是"用户"——
# 用户的面积没有意义，会变成 `用户·面积=150平` 这种说不出人话的条目。
_ATTR_SPACE = {"面积", "户型"}
# 生活：实测「快递寄到菜鸟驿站」「健身房在小区广场」「月供3000」全漏。
_ATTR_LIFE = {"邮箱", "快递地址", "健身房", "起床时间", "房贷", "银行卡"}
# 2026-12-01：把「问题」从属性白名单里删掉了。它不是属性，是杂质 —— 谁都问不出
# 「NAS 的问题是什么」这种话，命中了也没法用来定位。留着它的实际后果是模型把整句
# 用户提问抽成事实：库里 21 条里有 `用户·问题 = 这些跑出来的索引能不能换一下文件路径
# 就给nas上的同样的文件夹用`（2026-11-30 22:08 抽出）、`panel.html·问题 = md5 xxx`。
# 已有 7 条有效的暂不删：里面 `Keepass·问题 = 插件锁屏后弹不出来，把 Keepass 加进
# 动画例外才修好` 是真实的故障档案，一刀切会连带清掉。

FACT_ATTRS = (
    _ATTR_HARDWARE | _ATTR_SOFTWARE | _ATTR_PERSON
    | _ATTR_HEALTH | _ATTR_FAMILY | _ATTR_ACCOUNT | _ATTR_MISC
    | _ATTR_VEHICLE | _ATTR_WORK | _ATTR_SPACE | _ATTR_LIFE
)

# prompt 里的属性清单从 FACT_ATTRS 生成，不再手写第二份。
# 此前 prompt 和 FACT_ATTRS 是两份手写清单，扩白名单必然漏改一处：
# 白名单加了模型不知道要抽，prompt 加了白名单又会丢掉。现在只有一份真源。
_ATTR_LIST = "/".join(
    sorted(_ATTR_HARDWARE | _ATTR_SOFTWARE | _ATTR_VEHICLE | _ATTR_SPACE)
    + sorted(_ATTR_PERSON | _ATTR_HEALTH | _ATTR_FAMILY | _ATTR_ACCOUNT | _ATTR_MISC)
    + sorted(_ATTR_WORK | _ATTR_LIFE)
)

EXTRACT_PROMPT = f"""从下面这段记忆里抽取"主体+属性+值"三元组。属性只允许：{_ATTR_LIST}。
没有明确数值或明确结论就不要抽，宁少勿多。只输出 JSON 数组，不要解释：
[{{"s":"NAS","a":"内存","v":"10","u":"GB"}}]
补充规则（2026-11-30）：如果原文明确说了主人**正在用/长期用**某个软件，就用该软件的品类当属性，
例如"我用的是小狼毫""从微软拼音转过来的" → {{"s":"用户","a":"输入法","v":"小狼毫","u":""}}；
"新装的浏览器是 EGO" → {{"s":"用户","a":"浏览器","v":"EGO","u":""}}。
只在原文确实点名了软件、且能判断是谁在用的时候才抽，猜的不许写。
补充规则（2026-12-01）：主人本人和家里人的档案、健康情况也要抽，主体写"用户"或"孩子"或"配偶"。
例如"我49岁，180，76公斤" → 年龄 49、身高 180、体重 76 三条；
"血压高、血糖也高" → {{"s":"用户","a":"血压","v":"高血压","u":""}} 与 {{"s":"用户","a":"血糖","v":"高血糖","u":""}}；
"老婆叫某某" → {{"s":"用户","a":"配偶","v":"某某","u":""}}。
配偶的信息记在主人名下（主体写"用户"、属性写"配偶"），不要把"配偶"当主体单立一条，
否则和库里已有的「用户·配偶」变成两份重复。孩子另立主体「孩子」是对的。
同一个属性只写最主要的那一个值。插件、扩展、皮肤、主题这类附属物不是属性值，别抽：
"代码都写在 VS Code 里，装了个 Copilot 插件" 只抽 {{"s":"用户","a":"编辑器","v":"VS Code"}}，
不许再给一条 编辑器=Copilot。
补充规则（2026-12-04）：客户、朋友、同事、供应商、业主这类第三方的事实，主体写**具体人名**，
不许写成"用户""孩子""配偶"。之前"客户李姐电话 138****1234"被抽成 用户·手机号，
等于把客户的号码记成主人自己的，是错事实。
例如 → {{"s":"李姐","a":"手机号","v":"138****1234","u":""}}；"客户王总预算35万" → {{"s":"王总","a":"预算","v":"35","u":"万"}}。
主体只能写原文里出现过的那个人，原文没名字就不抽。

只抽原文明确写出来的，不要从上下文推断；不确定主体是谁就别抽。"""
# 明显不是"主体"的东西：文件名、字段名、路径、日期、纯数字
_BAD_SUBJECT = re.compile(
    r"(\.(md|json|db|py|sh|txt|tgz|zip|log|csv|xlsx?|yaml|yml)$)"
    r"|^[\d.\-/]+$"
    r"|^(日期|时间|数量|参数|备注|说明|标题|内容)$"
    r"|(20\d\d[-/]\d\d)|(\\|/|:)"
)
_BAD_UNIT = {"行", "字节", "byte", "bytes", "毫秒", "ms"}

# 2026-12-01（本轮）：容量类属性的单位写法归一。
# 实测同一张 memory 表里同时存在 `64 m`、`15.8 G`、`307 M`、`288 MB`、`12 GB` 五种写法，
# 全是模型按原文缩略抄下来的。单看无所谓，一旦要比较大小（谁的容器内存更紧张）就没法算。
# 只对容量类属性生效，其它属性（版本/型号）的单位原样保留。
_CAPACITY_ATTRS = {"内存", "显存", "容量"}
_UNIT_ALIAS = {
    "k": "KB", "kb": "KB",
    "m": "MB", "mb": "MB",
    "g": "GB", "gb": "GB",
    "t": "TB", "tb": "TB",
}


def _norm_unit(attr: str, unit: str) -> str:
    u = (unit or "").strip()
    # 2026-12-01（本轮）：端口号本身没有单位，模型却常把"端口"这个属性词抄进 unit，
    # 抽成英文 port 的也有（实测 `FTP·端口 = 21` 被写成 `21port`，显示成"21port"很碍眼）。
    # 端口类属性一律清空单位。
    if attr in ("端口", "只读端口"):
        return ""
    if attr in _CAPACITY_ATTRS:
        return _UNIT_ALIAS.get(u.lower(), u)
    return u

# 2026-12-01：个人档案/健康/家庭/账号这四类属性，主体必须是人。
# 扩白名单后模型很可能把"NAS 用了 3 年"抽成「NAS·年龄=3 年」，
# 或把"孩子的数学作业每天 20 道"抽成「数学作业·年龄」。这类跨类误抽靠白名单挡不住，
# 只能按组约束主体。硬件/软件/杂项不受此限。
_ATTR_NEEDS_HUMAN = _ATTR_PERSON | _ATTR_HEALTH | _ATTR_FAMILY | _ATTR_ACCOUNT

# 2026-12-04（#90）：第三方主体的识别。
# 起因：「客户李姐电话 138****1234」被抽成 `用户·手机号`，客户号码变成主人自己的。
# 两层都要改：这里放行"姓+总/姐/哥"这类称呼，提示词那边负责教模型别乱改主语。
# 范围刻意收窄，只认明确的泛称和"王总/李姐"式叫法，不认任意中文串——
# 放太宽会让「NAS·年龄」这种跨类误抽重新进来。
_THIRD_PARTY = re.compile(
    r"^(客户|甲方|乙方|业主|朋友|同事|供应商|邻居|亲戚|同学|房东|租客)[^\s]{0,6}$"
    r"|^[\u4e00-\u9fa5]{1,3}(总|姐|哥|经理|师傅|老师|主任|老板|医生)$"
)
_HUMAN_SUBJECT = re.compile(
    r"^(用户|主人|我|孩子|儿子|女儿|配偶|老婆|媳妇|妻子|老公|爱人|父亲|母亲|爸|妈"
    r"|她|大总管|本鱼"
    + "".join("|" + re.escape(n) for n in persona_names())
    + r")$"
)
# 反向：硬件类属性的主体不能是人。实测"住在某某市某某区，家里是90平米的小房子"
# 会抽出 `用户·尺寸 = 90平米` —— 用户的尺寸没有意义，房子面积的主体该是房子。
# 品牌的正确主体是 6700XT / NAS / mnemo，不是"用户"。
_ATTR_NEEDS_DEVICE = _ATTR_HARDWARE

# 2026-12-01（本轮）：天然单值的属性 —— 一个主体只会有「一个」正确值。
# 一个人只用一个主输入法、一个主浏览器、一个主编辑器、一个年龄、一个血糖结论。
# 同一次抽取里出现两条同主体同属性时，后一条会把前一条关成历史行（profile 主键是
# 主体+属性），实测就是这样让「编辑器 = Copilot」顶掉「编辑器 = VS Code」的。
# 排除在外的：端口 / 型号 / 规格 / 备份方案 / 品牌 / 尺寸 —— 这些天生多值，
# 同一台机器同时有 7788 和 7790 两个端口，去重就变成丢数据。
_SINGLE_VALUED = (
    _ATTR_SOFTWARE | _ATTR_PERSON | _ATTR_HEALTH | _ATTR_FAMILY | _ATTR_ACCOUNT
)

# 2026-12-01（本轮）：天然多值的属性 —— 一个主体本来就有「好几种」并存的值。
# 库里被这条缺陷坑得最惨的两个：
#   `NAS·备份方案` 攒了 9 行历史，最后只剩 1 条有效 ——「每天六趟 robocopy 拉回」
#   「进容器跑 sqlite backup」「local-bak-20261126a~g」「手机备份-某某」「HBS 版本链」
#   七八种并行存在的备份方案，被后写的依次顶掉，有效集里只剩一句总原则。
#   `NAS·问题` 攒了 8 行，也是同样的死法：内存近满 / 并发 502 / docker exec heredoc
#   五条真问题被最后一条「476,286 条索引中 282,379 条」全顶掉。
# 表结构本来是允许的（唯一索引是 subject+attr+valid_from 三元，不是二元），
# 限制纯粹来自 upsert 里那句「插完新行就把所有旧行 valid_to 关掉」。
# 这四类改成：不同值并存，不关旧行；同值仍然只刷新时间（走上面的同值分支）。
_MULTI_VALUED = {"备份方案", "问题", "端口", "只读端口"}

# 2026-12-01：配置常量形态。这类值是"某个变量等于多少"，不是可召回的事实：
# 全大写标识符（RATE_LIMIT / CREDIT_TTL / BOUNDARY_MAX）、带下划线分隔的大数
# （3_600_000）、十六进制字节串（28 B5 2F FD）。不限属性，因为删了"参数"之后
# 它们会改头换面往"规格/版本"里钻。
# 注意必须"含下划线或至少 10 位"才算，否则 AMD、EGO、U2419H 这些正经品牌/型号
# 会被一起打死（首版漏了这个，实测误伤 5 条有效事实，已修）。
_CONFIG_VALUE = re.compile(
    r"^(?=[A-Z0-9_]+$)(?=.*_)[A-Z][A-Z0-9_]{4,}$"
    r"|^[A-Z][A-Z0-9_]{9,}$"
    r"|^\d[\d_,]*_\d[\d_,]*$"
    r"|^[0-9A-F]{2}(?:\s+[0-9A-F]{2})+$"
)

# 2026-12-01（本轮）：两个属性专治「属性名对、语义错」。
# 「备份方案」和「规格」是最容易被塞进「操作指令」和「判断句」的两个槽位：
#   `日记·备份方案 = 不推送`、`homefile-ro·备份方案 = 回滚 docker rm -f homefile-ro`
#   `接口·规格 = 不会自动重算向量`、`服务·规格 = 有缓存`
# 这些值都以动作或判断开头，讲话人是在交代「怎么做」而不是「是什么」。
# 用真实值回归：库存 16 条备份方案 + 4 条规格实测 23/23 判定正确，
# 以「备份」「NAS」「文件名」等名词开头的正经方案全部放行。
_IMPERATIVE_START = re.compile(
    r"^(把|删除|删掉|不要|不许|别|回滚|迁出|替换|改成|改到|放到|执行|运行|"
    r"停止|启动|清理|卸载|安装|拉回|推送|不启动|不停止|不删除|不推送|不提议|不碰)"
)
_COMMAND_TRACE = re.compile(r"(→|->|&&|docker\s|rm\s+-f|kill\s|reboot)")
_JUDGEMENT_START = re.compile(
    r"^(不会|不支持|不能|不可以|不|有|已经|支持|可以|能|"
    r"单条|每条|最多|限制|截断|上限|最长|默认)"
)
# 只对这两个属性生效，其余属性不受影响（避免误伤"版本=1.5.0.1415b"这类正常值）。
_STRICT_ATTRS = {"备份方案", "规格"}


def _fact_ok(subject: str, attr: str, value: str, unit: str) -> bool:
    """写入侧质量门：宁可少一条事实，也不要让垃圾事实被置顶污染答案。

    实测过的坏样本：`日期|日期|2026-11-18`、`评估报告-2026-11-18T06-35-53.md|尺寸|470 行`、
    `L1 打|数量|12 题`、`other_emoji|参数|已注释停用`。
    2026-12-01 补：`CREDIT_TTL|参数|3_600_000`、`zstdDecompressSync|参数|28 B5 2F FD`
    这类配置常量改由 _CONFIG_VALUE 挡，属性白名单已不含"参数""数量"。
    """
    s, a, v, u = subject.strip(), attr.strip(), value.strip(), unit.strip()
    if not s or not a or not v:
        return False
    if a not in FACT_ATTRS:
        return False
    # 2026-12-01（本轮）：主体不能等于属性名。
    # 实测：备份心跳那条真实记忆被抽成 `备份方案·备份方案 = 7份逐日快照…` ——
    # 模型把属性名当成了主语（正文第一句是"备份心跳（固定更新这一条）"）。
    # 这种行写进库里，画像里会出现「备份方案的备份方案是…」这种说不出人话的条目。
    if s == a:
        return False
    # 2026-12-01：档案/健康/家庭/账号类只认人当主体，挡"NAS·年龄""显卡·血压"这类跨类误抽。
    if a in _ATTR_NEEDS_HUMAN and not (
        _HUMAN_SUBJECT.match(s) or _THIRD_PARTY.match(s)
    ):
        return False
    if a in _ATTR_NEEDS_DEVICE and _HUMAN_SUBJECT.match(s):
        return False
    # 2026-12-04：空间类属性主体必须是物体。实测"我家是90平米的小房子"容易被抽成
    # `用户·面积=90平米`，而用户的面积没有意义——房子面积的主体该写"房子"。
    if a in _ATTR_SPACE and _HUMAN_SUBJECT.match(s):
        return False
    if len(s) > 20 or len(v) > 40:
        return False
    if _BAD_SUBJECT.search(s):
        return False
    if _CONFIG_VALUE.match(v):  # 配置常量、标识符、字节串不是事实
        return False
    if u in _BAD_UNIT:
        return False
    if ("/" in v or "\\" in v) and a != "备份方案":
        return False
    if a == "日期":  # 日期本身不是可召回的事实
        return False
    if a == "尺寸" and re.fullmatch(r"\d+(\.\d+)?", v) and not u:
        return False
    # 「备份方案」「规格」只收名词短语：动作指令（回滚/不推送/把X加进…）、
    # 命令痕迹（→、docker rm -f）、判断句（不会…/有缓存）一律不是「是什么」。
    if a in _STRICT_ATTRS:
        if _IMPERATIVE_START.match(v) or _COMMAND_TRACE.search(v) or _JUDGEMENT_START.match(v):
            return False
    return True



_GROUND_STRIP = re.compile(r"[\s，。、；：,.;:（）()\[\]【】「」“”\"'\-—_/]")
_STRONG_TOKEN = re.compile(r"[0-9A-Za-z]+")

# 2026-12-11（W-1211）：抽取健康度计数。起因是这条管线静默断了 8 天没人发现 ——
# 日志里只有 info/warning，`/health` 只报库有多少条，没人知道"今天抽了几次、失败几次"。
# 这几个数字直接进 /health，断了在探活上就能看见。
_EXTRACT_STATS = {"ok": 0, "zero": 0, "fail": 0, "last_ok": "", "last_fail": "",
                  # 2026-12-11：切 on 后要能在 /health 直接看拦了多少，不必 grep 日志。
                  # raw=模型原始返回条数，kept=过闸后保留条数，
                  # grounded_reject=接地闸丢弃，dedup=单值属性同批去重丢弃。
                  "raw": 0, "kept": 0, "grounded_reject": 0, "dedup": 0,
                  # 2026-12-14：被模型端限流（429/503）挡下的次数。它不算"失败"——
                  # 这条记忆本身没问题，是对方让慢一点，所以单独一个数，别混进 fail。
                  "rate_limited": 0}


def extract_stats() -> dict:
    """给 /health 用的抽取健康度快照（本进程累计）。"""
    return dict(_EXTRACT_STATS)


def _ground_norm(x) -> str:
    """接地比对用的归一化：全角转半角、去空白与常见标点，不改变字序。"""
    import unicodedata
    s = unicodedata.normalize("NFKC", str(x or ""))
    return _GROUND_STRIP.sub("", s)


def _grounded_tokens(value, ground: str) -> bool:
    """值里的数字串和 ASCII 词，逐个必须能在原文（已归一化、已小写）里找到。

    纯中文措辞允许改写（模型常把长句压成短语）；编造的端口号、版本号、型号
    一定露馅。单字符 token（"7"、"A"）信号太弱，跳过。
    """
    if not ground:
        return True
    g = ground.lower()
    for tok in _STRONG_TOKEN.findall(str(value or "")):
        t = tok.lower()
        if len(t) < 2:
            continue
        if t not in g:
            return False
    return True


def extract_facts(settings, text: str, timeout: float = 25.0) -> list[dict[str, Any]]:
    """写入旁路：一次 LLM 调用把新记忆里的事实抽出来。失败返回空，绝不影响写入。"""
    import urllib.request

    url = (settings.llm_url or "").rstrip("/")
    if not url or not settings.llm_model or not text:
        return []
    payload = {
        "model": settings.llm_model,
        "temperature": 0,
        "max_tokens": 200,
        "messages": [
            {"role": "system", "content": "你是信息抽取器，只输出 JSON 数组。"},
            {"role": "user", "content": EXTRACT_PROMPT + "\n\n" + text[:900]},
        ],
    }
    req = urllib.request.Request(
        url + "/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {settings.llm_key}" if settings.llm_key else "",
        },
        method="POST",
    )
    # 2026-12-01：原来这里是一发定生死 —— `except Exception: return []` 把网络抖动、
    # 限流、超时、解析失败全部静默吞成"这段没有事实"。证据：同一段文本、同一份配置，
    # 前一次调用返回 []，紧接着的下一次返回 10 条正确事实。也就是说这条记忆的事实
    # 就这样永久没了，日志里连一行都不留。这是"漏抽"里最隐蔽的一段，
    # 比属性体系窄更难查——属性窄至少是稳定地漏，这里是随机地漏。
    # 现在改成重试一次并记日志；两次都失败才算没有事实。
    items: Any = []
    for attempt in (1, 2):
        try:
            # 2026-12-14：冷却期内不打网络。画像是写入路径上顺带抽的，
            # 在这里重试一次等于让写请求陪等一次 429，必须提前跳出。
            guard()
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = json.loads(resp.read().decode("utf-8", "replace"))
            content = (body.get("choices") or [{}])[0].get("message", {}).get("content", "") or ""
            m = re.search(r"\[[\s\S]*\]", content)
            if not m:
                log.info("profile extract: 模型没给 JSON 数组（%d 字）", len(content))
                _EXTRACT_STATS["ok"] += 1
                _EXTRACT_STATS["zero"] += 1
                _EXTRACT_STATS["last_ok"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                return []
            items = json.loads(m.group(0))
            _EXTRACT_STATS["ok"] += 1
            _EXTRACT_STATS["last_ok"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            if not items:
                _EXTRACT_STATS["zero"] += 1
            break
        except RateLimited as exc:
            # 不重试、不算失败：限流不是这条记忆的问题。原文事实以后靠重抽/补抽捡回来。
            log.info("profile extract 跳过（模型限流）：%s", exc)
            _EXTRACT_STATS["rate_limited"] += 1
            return []
        except Exception as exc:
            if attempt == 1:
                log.info("profile extract retry (%s: %s)", type(exc).__name__, exc)
                time.sleep(0.4)
                continue
            log.error("profile extract failed twice, 这段记忆没有抽事实 (%s: %s)",
                      type(exc).__name__, exc)
            _EXTRACT_STATS["fail"] += 1
            _EXTRACT_STATS["last_fail"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            return []
    out = []
    seen: set[tuple[str, str]] = set()
    _ground = _ground_norm(text)
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict):
            continue
        s = str(it.get("s") or "").strip()
        a = str(it.get("a") or "").strip()
        v = str(it.get("v") or "").strip()
        if not s or not a or not v or len(v) > 40 or "/" in s or "\\" in s:
            continue
        if not _fact_ok(s, a, v, str(it.get("u") or "")):
            continue
        # 2026-12-11（W-1211）：接地闸。影子跑 8 天 2382 行、479 条事实，逐条复核后发现
        # 模型会用自己的先验往原文里"补"没写的东西：一条根本没提端口的记忆被抽成
        # `ai-magpie·端口=3425`，一条讲备份轮转的文档被抽成 `用户·备份方案=最近14天逐日…`。
        # 这些一旦切 on 就进 profile 表，还会被档案直查顶到首位。
        #
        # 但整值字面比对太严：模型常把「重要文件存三份：NAS 一份、移动硬盘一份、加密云盘
        # 一份，每月检查」写成「NAS、移动硬盘、加密云盘各一份，每月检查」——这是对的重述，
        # 字面查不到，整值比对会把 8 条好事实全毙掉。
        # 所以只校验"强标识 token"：值里出现的数字串和 ASCII 词，逐个要在原文出现。
        # 中文措辞允许改写，编造出来的端口号/版本号/型号则一定露馅。
        if not _grounded_tokens(v, _ground):
            _EXTRACT_STATS["grounded_reject"] += 1
            log.info("profile extract 接地闸：%s·%s=%r 原文查无此标识，丢弃", s, a, v)
            continue
        # 2026-12-01（本轮）：单值属性同批只留第一个。
        # 实测缺陷：输入「代码都写在 VS Code 里，装了个 Copilot 插件」，模型照规则
        # 返回两条 {编辑器: VS Code} 和 {编辑器: Copilot}。profile 主键是「主体+属性」，
        # 副本上写完生效的是 Copilot —— 编辑器被一个插件顶掉了，VS Code 被关成历史行。
        # 只对天然单值的属性去重；端口/型号/规格/备份方案这些天生多值的一律不动
        # （mnemo·端口 同时有 7788 和 7790，两条都是真的，去重就会丢）。
        key = (s, a)
        if a in _SINGLE_VALUED:
            if key in seen:
                _EXTRACT_STATS["dedup"] += 1
                log.info("profile extract 去重：%s·%s 同批第二个值 %r 丢弃（保留先出现的）", s, a, v)
                continue
            seen.add(key)
        out.append({"s": s, "a": a, "v": v, "u": _norm_unit(a, str(it.get("u") or ""))})
    _EXTRACT_STATS["raw"] += len(items) if isinstance(items, list) else 0
    _EXTRACT_STATS["kept"] += len(out)
    return out


def upsert(
    db,
    subject: str,
    attr: str,
    value: str,
    unit: str = "",
    valid_from: str = "",
    source_id: str = "",
    source_kind: str = "manual",
    confidence: float = 0.8,
) -> dict[str, Any]:
    """写一条事实。同 subject+attr 出现不同值 → 旧行 valid_to 关闭，新行生效。"""
    subject = (subject or "").strip()
    attr = (attr or "").strip()
    value = str(value or "").strip()
    if not subject or not attr or not value:
        raise ValueError("subject/attr/value 都不能为空")
    skey, akey = _key(subject), _key(attr)
    ts = now_iso()
    vf = (valid_from or ts)[:19]
    old = db.q(
        "SELECT id, value, source_kind, confidence FROM profile WHERE subject_key=? AND attr_key=? "
        "AND COALESCE(valid_to, '') = '' ORDER BY updated_at DESC",
        (skey, akey),
    )
    # 同值只刷新时间，不关不插
    for row in old:
        if str(row["value"]).strip() == value:
            # 2026-12-01：同值刷新也只在置信度不降的前提下。原来直接写传入的 confidence，
            # 人工核对过的 0.95 会被模型抽的同值刷成 0.75，白丢一档可信度。
            db.execute(
                "UPDATE profile SET updated_at=?, confidence=MAX(confidence, ?) WHERE id=?",
                (ts, float(confidence), row["id"]),
            )
            db.commit()
            return {"id": row["id"], "updated": True, "superseded": 0}

    # 2026-12-01：模型抽的值不许盖掉人工核对的值。
    # 实测：手工录的「用户·年龄=49」(0.95)、「孩子·姓名=家人」(0.92) 一旦被
    # 一段随口提到年龄的流水抽中，旧行 valid_to 被关、新的 0.75 行生效 ——
    # 画像里最该可信的那批人被模型随口一抽就换掉了。
    #
    # 2026-12-11 收口：原来还留了「旧行置信度不高于抽取值(0.75)就允许覆盖」的口子。
    # 实测全库 39 条 manual 行置信度正好是 0.70（全是联系人地址/单位），
    # 一旦 profile.extract 从 shadow 切 on，这些人就是第一批被抽取值顶掉的。
    # 人工录的东西再低分也是人确认过的，改它应该人工去改，不该由模型顺手覆盖 ——
    # 现在改成：extract 一律不动非 extract 行，不再比置信度。
    if source_kind == "extract":
        for row in old:
            _os = (row["source_kind"] or "manual")
            if _os != "extract":
                log.info(
                    "upsert 跳过：%s·%s 已有 %s 事实 %s(%.2f)，抽取值(%.2f)不覆盖",
                    subject, attr, _os, row["value"], float(row["confidence"] or 0), float(confidence),
                )
                return {"id": row["id"], "updated": False, "superseded": 0,
                        "skipped": "non-extract-exists"}

    # 2026-12-01 修：原来是「先关旧行 → 再插新行」，插入失败（非 IntegrityError，
    # 比如磁盘满、库被锁、约束变化）时旧行已经 valid_to 关闭、新行又没进去，
    # 这条事实就彻底断链——全库查不到任何有效行，且不报错。
    # 改成「先插新行 → 成功后关旧行」：插入失败则事务回滚，旧行原样有效，
    # 最坏情况是短暂出现两行同时有效（lookup 取 updated_at 最新的），比断链好。
    pid = "pf_" + uuid.uuid4().hex[:16]
    # 2026-12-01（本轮）：多值属性并存时，valid_from 必须精确到微秒。
    # 唯一索引是 (subject_key, attr_key, valid_from)，而 now_iso() 只到秒 ——
    # 同一次抽取里连着写 NAS·备份方案 两条，第二条会撞索引，重试后还是同一秒，照样撞。
    multi = attr in _MULTI_VALUED
    if multi and not valid_from:
        vf = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    else:
        vf = (valid_from or ts)[:19]
    sql = (
        "INSERT INTO profile(id, subject, subject_key, attr, attr_key, value, unit,"
        " valid_from, valid_to, source_id, source_kind, confidence, created_at, updated_at)"
        " VALUES(?,?,?,?,?,?,?,?,'',?,?,?,?,?)"
    )
    args = [pid, subject, skey, attr, akey, value, unit or "", vf, source_id or "",
            source_kind or "manual", float(confidence), ts, ts]
    try:
        db.execute(sql, tuple(args))
    except sqlite3.IntegrityError:
        # 2026-12-07（T-292）：原来这里只把 valid_from 退回「整秒」再试一次。
        # 可唯一索引正是 (subject_key, attr_key, valid_from)，同一秒里已有行时照样撞，
        # 于是 POST /v1/profile 直接 500（近 24 小时 20 次），调用方以为自己写成功了——
        # 事实静默丢失。改成一格一格往后挪微秒，最多 20 次；还不行才抛。
        _base = datetime.datetime.now(datetime.timezone.utc)
        for _i in range(1, 21):
            args[7] = (_base + datetime.timedelta(microseconds=_i)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            try:
                db.execute(sql, tuple(args))
                break
            except sqlite3.IntegrityError:
                if _i == 20:
                    raise
        vf = args[7]
    # 新行已落库，再关旧行。多值属性不关 —— 它们本来就该并存。
    if not multi:
        for row in old:
            db.execute("UPDATE profile SET valid_to=?, updated_at=? WHERE id=?", (vf, ts, row["id"]))
    db.commit()
    return {"id": pid, "updated": False, "superseded": 0 if multi else len(old)}
