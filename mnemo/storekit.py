"""核心记忆引擎：写入、混合检索（RRF）、联想、反馈、统计。

检索架构（借鉴 Mem0 多信号召回 + MemSearch 的 RRF 融合 + Graphiti 的图遍历）：

     query
       ├── 向量通道   (bge-small-zh cosine, 语义近邻)
       ├── 全文通道   (SQLite FTS5 trigram, 中文子串/型号精确命中)
       ├── 模糊通道   (LIKE 兜底, 处理 2 字短词)
       ├── 时近通道   (最近写入, 抓住"刚刚说过"的上下文)
       └── 重要通道   (importance 排序, 抓住铁律/偏好)
              ↓  RRF(k=60) 融合
              ↓  图上扩散（1 跳邻居按边权加分，实现"联想"）
              ↓  遗忘系数 × 重要性 × 策略权重 重排
            结果（每条带通道排名溯源）
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import struct
import threading
import time
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

import numpy as np

from .config import Settings, data_root
from .decay import recency_factor  # 2026-12-05（T-1205-97）遗忘曲线接进排序
from .text import normalize  # 2026-12-14（T-1214C）线索词判据要按统一口径归一化标题
from .db import Database, now_iso
from .decay import KIND_HALF_LIFE, climb, confidence_for_source, decayed, half_life_for, half_life_map
from .embed import Embedder, LargeReranker, l2norm, pack, unpack
from . import expand as qexpand
from . import profile as mprofile
from .gate import rule_verdict
from .redact import redact_credentials
from .text import (
    LIKE_STOP,
    clip,
    content_hash,
    detect_kind,
    extract_entities,
    fts_query,
    index_tokens,
    has_negation,
    normalize,
    score_importance,
    segment_terms,
    summarize_extract,
)

log = logging.getLogger("mnemo.store")

# 2026-12-07（T-271）：口头说的日子 → 库里写日期的两种写法。
# 起因：问「12 月 5 号日记里落了哪些结论」，库里那天那条标题写的是「豆包每日记忆 2026-12-05」，
# 三个通道一个都没接住——口头「X 月 X 号」和书面「2026-12-05」在字面上零重叠。
# 只影响问句里真出现「N 月 N 号/日」的情况，别的问法一个字都不动。
_DATE_CN_RE = re.compile(r"(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]")

# 2026-12-07（T-279）：「在问一个值」的判据。
# 只认明确的取值问法（哪个/哪款/多少/多久/几号/几次/是什么/叫啥），
# 不认「什么」这种万能词，否则一半问句都会被当成问值。
VALUE_Q_RE = re.compile(r"(哪个|哪款|哪一|哪台|多少|多久|几号|几个|几次|几天|几点|叫什么|是什么|是哪个|叫啥)")

# 2026-12-07（T-279 b）：标题挂「结案标记」的判据。
# 这类条是「过去出过错、后来修好了」的病例记录，标题上标着（已修）（已解决）之类。
# 它们天然跟问句字面贴得最近（错的那件事往往就是问句里的主语），但问「现在是多少」
# 时，答案是那条现状/事实记录，不是病历。
INCIDENT_TITLE_RE = re.compile(r"[（(]已(修|解决|恢复|完成|处理|上线|生效)")

# 2026-12-07（T-288）：两类「问法在要什么」的线索，都是「问句里的话 ↔ 标题里的话」对位。
# ①问「怎么办/怎么修」——答案条标题通常直接写着「怎么修：三步改数据」；
#   而讲同一主题的「规矩类条目按主题分流」只是把词占满，不是在教修法。
FIX_Q_RE = re.compile(r"(怎么修|怎么办|咋办|怎么改|怎么弄|怎么处理|怎么解决|咋修|怎么补救|坏了|是不是坏|不好使|不正常|出毛病|卡住不动)")
FIX_TITLE_RE = re.compile(r"(怎么修|怎么改|三步|步骤|改数据|怎么处理|怎么解决|修法|已修|已解决)")
# ②问「许不许/有没有例外」——答案条标题里写着「不许/不得/禁止/只许」；
#   而讲同一件事的「配置只在网关侧改」也是一条规矩，但标题没有禁令词。
# 2026-12-14（T-1214B）：加「怎样避免/怎么防止/要不要提醒」这类**预防型求助**。
# 起因：Q7「怎样避免密码弄丢」第 1 名是「六组邮箱配过应用专用密码」这条事实，
# 真答案「账号密码一律不入记忆库」排到第 3；Q37「装的软件默认往 C 盘写，要不要提醒我」
# 同理被 preference 条压。预防型问句要的是「规矩」，不是「曾经发生过什么」，
# 所以并进禁令类线索：标题带禁令词的规矩条吃加成。
BAN_Q_RE = re.compile(r"(不许|不得|禁止|允许|准用|能不能|可不可以|怎样避免|怎么避免|如何避免|怎么防止|如何防止|要不要提醒|要不要拦|该不该拦)")
BAN_TITLE_RE = re.compile(r"(不许|不得|禁止|只许|不许调|一律不|先报告)")

# 2026-12-14（T-1214C）：问句与标题共用「同一类线索词」时的标题加成判据。
# 起因两例（尺子实测，真答案都排在第 3 名）：
#   1) Q47「我老婆在你那儿备注成什么」→ 第 1 名是「配偶：某某」这条姓名事实。
#      「备注」和「姓名」是两件事，用户问的是 QQ 上怎么标的，答案标题写着「昵称」。
#   2) Q10「选股要看成交量放大」→ 第 1 名是「下跌日选股通过率低属正常」这条事件结论。
#      问的是口径，答案标题里就写着「怎么算」「口径」。
# 只认这两组词，不做同义扩展：宁可少救一道，也不要把排序调成「照着题库的说法走」。
REMARK_TITLE_WORDS = ("备注", "昵称")
CALIBER_TITLE_WORDS = ("怎么算", "口径")


def clue_title_mult(ask_remark: bool, ask_caliber: bool, title: str, boost: float) -> float:
    """问句要「备注」/「怎么算」且标题写着同类词时，返回 boost；否则 1.0。

    boost <= 1.0 表示这层关着（policy.clue_title_boost 默认 1.0），一律返回 1.0，
    保证关掉时与旧行为逐位一致。
    """
    if boost <= 1.0 or not title:
        return 1.0
    t = normalize(title)
    if ask_remark and any(w in t for w in REMARK_TITLE_WORDS):
        return boost
    if ask_caliber and any(w in t for w in CALIBER_TITLE_WORDS):
        return boost
    return 1.0

# 2026-12-14（T-1214D）：问句主语 vs 标题主语。
# 起因是尺子上还剩两道"同一件事、只有主语不同"的近似重复条：
#   Q56「我的 QQ 昵称是什么」→ 第 1 名是「某人的 QQ 昵称是什么」（0.955），
#       自己要的那条（0.870）排第 2。两条标题除了主语一个字都不差。
#   Q47「我老婆在你那儿备注成什么」→ 第 1 名「配偶：某某」（0.372），
#       真答案「老婆的信息与权限边界」（0.354）第 2、「家人 QQ 号与昵称…」（0.283）第 3。
# 判据只认「问句里出现的人称/关系词」与「条目标题**开头**就是这个词」两件事同时成立，
# 标题开头是作者贴标签时最先想到的主语，比正文里遍地都是的"我"可靠得多。
# 不收裸「我」：库里标题以"我"开头的太多，加了会把一批不相干的条一起抬上来。
SUBJ_HEAD_TERMS = (
    "我的", "我老婆", "老婆", "老公", "媳妇", "家人",
    "妈妈", "爸爸", "孩子", "儿子", "女儿", "某人", "主人",
)


def subject_head_mult(q: str, title: str, boost: float = 1.0) -> float:
    """问句的人称主语就是标题开头那个主语时，返回 boost；否则 1.0。

    boost <= 1.0 表示这层关着（policy.subject_head_boost 默认 1.0），返回 1.0，
    保证关掉时与旧行为逐位一致。只看标题前 8 个字，正文不参与——
    正文里"我"到处都是，按正文判会把一堆不相干的条抬起来。
    """
    if boost <= 1.0 or not q or not title:
        return 1.0
    qn = normalize(q)
    tn = normalize(title)
    if not qn or not tn:
        return 1.0
    # 2026-12-14 二版：只认「标题以这个主语开头」。一版放宽到「前 8 个字里出现」，
    # 实测 Q47 把「配偶：某某｜老婆…」那条也抬了 1.5 倍（标题后半段提到"老婆"），
    # 两条互抢照旧、尺子一分没涨。开头才是作者给这条贴的主语。
    tn = tn.lstrip("【「『(（[")
    for t in SUBJ_HEAD_TERMS:
        if t in qn and tn.startswith(t):
            return boost
    return 1.0


def title_contain_mult(qn: str, tn: str, boost: float = 1.0) -> float:
    """问句原话整串出现在标题里时返回 boost，否则 1.0。

    入参都必须是已归一化的字符串（调用方每轮只归一化问句一次，标题在打分循环里归一化），
    这样一次查询只付一次 str.find 的代价。boost <= 1.0 表示这层关着，返回 1.0，
    关掉时与旧行为逐位一致。

    与 title_exact_boost 的分工：那条要求「标题整条等于问句」，事实条永远做不到
    （标题都是「问句 + 值 + 补档日期」）；这条只要求「问句是标题的一段」。
    与 title_boost/title_cover_boost 的分工：那两条按「命中词占词表比例」算，
    长标题沾的词多、占比也高，短而精确的事实条反倒被压——这里只认整串原话，长条蹭不到。
    """
    if boost <= 1.0 or not qn or not tn:
        return 1.0
    return boost if qn in tn else 1.0
# 字面上对不上，但语义上就是问自己。只认这几个，别的一律要求主体真出现在问句里。
SELF_SUBJECTS = {"用户", "我", "主人", "自己", "本人"}

# 主体名和口语名对不上的几对（只收已确认同指的，别乱加）。
# 问「记忆库服务跑在哪个端口」，事实主体写的是 mnemo；问「NAS 是什么型号」，有的主体写 QNAP。


def _persona_names() -> tuple[str, ...]:
    """人格名（data/persona_names.txt，一行一个，`#` 注释）。

    2026-12-11（S16）：原来这几个名字是写在别名表里的字面量，公开版不该带着别人的名字。
    只认人格名，不掺家人名——主体别名要精确，宽一点就会拉错条。
    """
    import os
    p = os.path.join(data_root(), "persona_names.txt")
    try:
        names = []
        for line in open(p, encoding="utf-8"):
            s = line.strip()
            if s and not s.startswith("#"):
                names.append(s)
        return tuple(names)
    except OSError:
        return ()


SUBJECT_ALIAS = {
    "mnemo": ("记忆库", "记忆", "mcp"),
    "qnap": ("nas", "威联通", "存文件那台机器", "存文件那台", "备份那台", "黑群"),
    # 2026-12-10（S13）：主人的口语里 NAS 就叫"存文件那台机器/备份那台/黑群"。
    # 不加这几条，档案层的「NAS·内存 10GB」事实会被主体闸判成"问句里没提 NAS"，
    # Q18「存文件那台机器的内存多大」就永远抬不上规格条（实测只到第 3）。
    "nas": ("威联通", "qnap", "存文件那台机器", "存文件那台", "备份那台", "黑群", "那台服务器"),
    # 2026-12-10（S13）：主体闸要认「PC」的日常叫法，否则加了「置顶前主体闸」之后，
    # 问「电脑配置/电脑内存多大」时「PC·内存 16GB」这条事实被判"问句里没提 PC"，置顶丢掉。
    # 刻意不收「机器」：它在主人嘴里既指 PC 也指 NAS，收了会把 Q18 那类题重新搅乱。
    "pc": ("电脑", "主机", "台式机", "本机", "我这台", "这一台"),
    "显卡": ("显卡", "gpu", "6700"),
    "dsh": ("网关", "路由"),
    "snowluma": _persona_names() + ("qq",),
}


def subject_in_query(subject: str, q: str) -> bool:
    """档案事实的主体，是不是问句里真在问的那个东西。

    为什么需要这道闸：见 _profile_prepend 里的说明——档案 lookup 只要属性词沾上就命中，
    「DSH 路由选模型的规矩」会命中「用户｜写进记忆」「用户｜后台任务」两条，然后把
    两条完全无关的记忆按 top×1.05 抬到第 1、第 2。主体闸就是问一句「这条说的是你要问的那件事吗」。
    """
    s = normalize((subject or "").strip())
    qq = normalize(q or "")
    if not s:
        return False
    if s in qq:
        return True
    for alias in SUBJECT_ALIAS.get(s, ()):
        if alias and alias in qq:
            return True
    if s in SELF_SUBJECTS:
        return ("我" in qq) or ("自己" in qq) or ("本人" in qq)
    return False


# 2026-12-07（T-280）：问句里「在问哪个属性」的线索词。收不准的不放，宁缺勿滥。
# 用途：同一主体下有多条事实（型号/显存/品牌/端口…）时，只置顶问句真正在问的那个属性。
# 起因：问「我的显卡是哪一款」，档案层把「显卡｜显存」（conf 0.95）排在「显卡｜型号」（0.9）前面，
# 置顶只取前 2 条，于是抬上来的是显存/品牌那两条的源记忆，硬件基线那条反而被挤下去。
ATTR_CUES = {
    "型号": ("型号", "哪款", "哪一款", "哪台", "什么款", "什么型号"),
    "显存": ("显存",),
    # 2026-12-07（T-283）：真实问句「电脑什么显卡」在事实层 0 命中——「显卡」既是主体
    # （显卡·显存/型号/品牌），也是主人口语里最常说的那个词。把它登记成属性线索后，
    # 配合下面「问的就是这个主体」的放行规则，问显卡就能带回显卡名下的全部事实。
    "显卡": ("显卡",),
    "内存": ("内存",),
    "版本": ("版本",),
    "端口": ("端口",),
    "体重": ("体重", "多重"),
    "身高": ("身高", "多高"),
    "品牌": ("品牌", "什么牌子", "哪家"),
    "价格": ("价格", "多少钱", "几块"),
    "容量": ("容量",),
    "地址": ("地址", "哪个目录", "哪个路径", "放哪里"),
    # 2026-12-07（T-284）：健康类口语——「早上起来嘴巴干」问的是身体这条事实
    # （用户·身体 = 高血压高血糖、老花眼、晨起口干口苦、严重打鼾、每日饮酒抽烟）。
    # 以前「身体」没线索词，档案闸只肯认属性名原样出现，于是这张卡永远不出。
    "身体": ("口干", "嘴干", "嘴巴干", "口苦", "打鼾", "打呼噜", "老花", "症状", "身体", "哪里不舒服"),
    # 2026-12-07（T-286）：血压/血糖是档案里各自独立的两条事实。「我血压血糖怎么样」
    # 一次问两个，以前只答血压——属性线索表里没这两个词，第二个属性根本没被认出来。
    "血压": ("血压", "高压", "低压"),
    "血糖": ("血糖", "血脂"),
}

# 2026-12-07（T-284）：这些属性只可能是「主人自己」的，问句里省掉主语也算数。
SELF_IMPLIED_ATTRS = {"身体"}


def attr_in_query(attr: str, q: str, asked: set) -> bool:
    """这条事实的属性，是不是问句在问的那个。

    三层判：①说得出属性名（asked 里认出来的）；②属性名原样出现在问句里；
    ③属性名去掉「型号/规格」这类后缀后沾问句，或里面的英文词（CPU 之类）沾问句。
    """
    a = str(attr or "").strip()
    if not a:
        return False
    if a in asked:
        return True
    an, qn = normalize(a), normalize(q or "")
    if an in qn:
        return True
    core = an.replace("型号", "").replace("规格", "").replace("名称", "")
    if core and core in qn:
        return True
    for tok in re.findall(r"[a-z]{3,}", an):
        if tok in qn:
            return True
    return False


def _line_overlap(line: str, qn: str) -> int:
    """一行事实和问句有多少个二字重合（用来挑「哪条事实最贴这个问句」）。"""
    ln = normalize(line or "")
    if not ln or not qn:
        return 0
    return sum(1 for i in range(len(qn) - 1) if qn[i:i + 2] in ln)


def asked_attrs(q: str) -> set:
    """问句里明确在问的属性集合。空集＝没看出来，那就不过这道闸。"""
    qq = normalize(q or "")
    return {a for a, cues in ATTR_CUES.items() if any(c in qq for c in cues)}


# 2026-12-07（T-283）：只给「模糊通道」用的同义词/错别字桥。
# 起因：抽 40 条真实问句重跑，两处成片落空——
#   ①问「备分策略」：库里写的是「备份」，切词得到 ['备分','策略']，前者一条都不中，
#     后者把「Everything 索引策略」顶上第 1；
#   ②问「小孩叫什么名字 哪天生的」：库里写的是「孩子：家人」，问句里没有「孩子」二字，
#     于是「名字」把一条「群里几个名字太像」的待办顶到第 1。
# 只在词表里补词，不动向量、不动标题原样通道（多塞词会把标题红利稀释掉）。
# 只收真听过、且不会误伤的说法；同义组之间是单向补词，不替换原词。
QUERY_SYNONYMS = {
    "小孩": ("孩子", "儿子"),
    "娃": ("孩子",),
    "嘴干": ("口干",),
    "嘴巴干": ("口干",),
    "打呼噜": ("打鼾",),
    # 2026-12-07（T-286）：「成交量放大」这套说法在选股那条口径记忆里写的是「量能放大比例」。
    # 实测问「成交量放大怎么算」，真口径条排第 2（0.15），第 1 是「只回两行，不要调用工具」
    # 这种指令模板条（0.22）——两边一个字都不重合，字面通道全空。
    "成交量": ("量能", "放量"),
    "放量": ("量能", "成交量"),
    "量能": ("成交量",),
    # 2026-12-07（T-287 b）：真实问句抽检里两条空的字面通道。
    # ①「日志保留多少天」——真答案条标题写的是「日志保留期」，问句只有「保留」，
    #   第 1 名却是讲快照节奏的现状条（0.22 对 0.16）。
    # ②「减重要算多少热量缺口」——真答案条写的是「1000 大卡缺口」，两边不沾，
    #   第 1 名落到讲注入量的统计口径条上。
    "保留": ("保留期",),
    "缺口": ("热量缺口",),
    # 2026-12-11（S21c）：「打哪个号」这类口语完全不沾「手机号」三个字。
    # 实测问「联系我打哪个号」，真答案「我的手机号｜135****9123」只排第 4（0.166），
    # 前三名全是 QQ 号分工/限流条（0.358/0.213/0.189）——「号」被读成 QQ 号；
    # 而「打到哪个号」更惨，前 12 名里根本没有它。反过来，问句里只要有「电话」或
    # 「手机号」，它稳居第 1（1.2~1.4 分），说明缺的只是这四个字的落点，不是排序。
    # 只收"打电话/联系人"这一个义项，不碰「号」单独出现（QQ 号/房号/工号都用它）。
    "打哪个号": ("手机号", "电话"),
    "打到哪个号": ("手机号", "电话"),
    "联系我": ("手机号",),
    # 2026-12-11（S21c）：问面积的两种说法之间没有共同实词。
    # 库里写的是「住成都郫都红光，家约90平」/「家里是90平米的小房子」，问的是「房子多大面积」
    # —— 「房子/家」「面积/平」各说各的，word 级一个字都不沾，真答案被「书房改卧室」
    # （0.259）和两条规矩条压在下面。只补「多大」这一问法，不碰「面积」单字。
    "多大面积": ("平米", "平方"),
    "几平米": ("面积", "平"),
}

# 2026-12-07（T-283）：这些属性存的是「清单/备注」，不是能直接回答主语的那个值。
# 实测问「以后 NAS 出问题优先用什么方式处理」，档案层把 4 条「NAS·问题」（与 PC 同时断电/
# 内存近满/偶发 502）按 4.15 分整排置顶，真正的铁律「NAS 优先 SSH」被压到第 2。
# 清单类事实不进卡片，也不许置顶；它们仍留在档案表里，需要时照样能查。
PROFILE_NO_ANSWER_ATTRS = {"问题", "备注", "说明", "情况", "其他", "清单", "待办"}


# 2026-12-07（T-280）：两类「问法在要什么」的线索。
# ①问「什么时候/最近一次」——答案条标题里通常就写着时间、心跳、最近一次；
# ②问「放哪个目录/路径」——答案条标题里通常直接摆着路径（/xxx/yyy）。
# 起因：「记忆库最近一次备份成功是什么时候」两条分几乎一样（0.278 对 0.281），
# 「NAS 上中转文件放哪个目录」第 3 名才是写着 /share/homes/ZG/_staging/ 那条。
WHEN_Q_RE = re.compile(r"(什么时候|最近一次|上次|哪一天|几点|多久|什么时候)")
WHEN_TITLE_RE = re.compile(r"(最近一次|时间|心跳|什么时候|几点|上次|上次备份|多久|周期|要多久)")
# 2026-12-07（T-285）：问时间时，标题写「最近一次/心跳/上次」的是「直接记着那个时间」，
# 写「时间/多久/周期」的只是「这话题跟时间有关」。两档要分开给力度，否则
# 「记忆库备份与恢复：总纲（…+ 恢复时间）」这种沾了个「时间」的条会和真心跳条一起加成，
# 反而把心跳条压住（实测总纲 0.315 对心跳 0.300）。
WHEN_TITLE_STRONG_RE = re.compile(r"(最近一次|心跳|上次|最后一次)")
# 2026-12-07（T-286）：问「怎么恢复」和问「怎么验备份」是两件事。
# 开头这条问的是步骤（拿回来），「恢复演练怎么验备份能用」答的是验收，不是它要的。
RECOVER_Q_RE = re.compile(r"(怎么恢复|如何恢复|恢复步骤|怎么还原|恢复流程|怎么找回)")
RECOVER_VERIFY_CUE_RE = re.compile(r"(验|演练|测试|检查|确认|证明)")
RECOVER_VERIFY_TITLE_RE = re.compile(r"(演练|怎么验|如何验|验收|检验)")
# 2026-12-07（T-286）：问「具体值」的问句（几号/多少/哪个端口/是什么型号…）。
# 这类题要的是某个事实的取值，而元认知类条（教训/结论/反思/计划）讲的是「怎么修、试过什么」，
# 哪怕字面全中也答不了值。只在这种问句上给元认知条降权，问「怎么查」「为什么」时不动。
FACT_VALUE_Q_RE = re.compile(r"(是什么时候|是多少|多少钱|多少|几点|哪一款|哪个端口|哪个版本|多大|多久|是什么型号|是什么版本|几号)")
# 2026-12-07（T-286）：「自指」词——谈本库自己怎么运转的词。
# 第一版只看 kind 不看内容，把「减重周期怎么算（kind=insight，标题带『多久』）」
# 一起压了，多跳推理题从第 1 掉到第 6、注入层 72→71。教训：降权要认「它在讲库」，
# 不能只认「它被标成 insight」。
SELF_REF_CUE_RE = re.compile(r"(记忆库|检索|召回|尺子|评测|打分|卡片|条目|源条|状态条|字面|向量|槽位|policy|政策|索引|排序)")
# 2026-12-07（T-286）：问「我当时原话怎么说的」这类，原话留档条才是答案，别打折。
RAW_QUOTE_Q_RE = re.compile(r"(原话|说过|我说过|怎么说的|留档|当时说)")
# 2026-12-11（S21c）：问句在问「规矩本身」时的意图词。有这些词，规矩/纪律条就是答案，
# 不许按「问具体值」折价。没有这些词、又问的是值（多少/多大/哪款），规矩条只是噪声。
RULE_INTENT_Q_RE = re.compile(
    r"(规矩|规则|纪律|口径|要求|规范|原则|铁律|注意什么|要注意|该不该|能不能|可不可以|"
    r"怎么做|怎么办|怎么弄|如何|流程|步骤|办法)")
PATH_TITLE_RE = re.compile(r"[\\/][A-Za-z0-9_.\-]+[\\/][A-Za-z0-9_.\-/\\]*")


# 2026-12-07（T-284）：「X 是谁」这类定义型短问句，要把主题从问句里剥出来。
# 用途见 store 里 identity_head_boost / 标题开头加成那段注释。
# 2026-12-11（R6）：结尾允许语气词与标点 —— 原版锚在「是谁$」，于是「某人是谁呀」识别不出来，
# 整个身份加成不生效，答案掉到第 4（实测）。问句尾巴多个「呀/啊/呢/嘛/哈？」不该改变意图。
_DEF_Q_RE = re.compile(
    r"^(?:请问|那|那么)?(.{2,10}?)(?:是谁|是啥|是什么人|是什么东西|是什么角色|是什么)"
    r"(?:呀|啊|呢|嘛|哈|哦)?[？?。！!，,]*$")
_DEF_INTRO_RE = re.compile(r"^(?:介绍一下|说说|讲讲)(.{2,10}?)(?:呀|啊|呢|嘛|哦)?[？?。！!，,]*$")


def identity_topic(q: str) -> str:
    """从「X 是谁 / 介绍一下 X」里剥出主题词；不是定义型问句就返回空串。"""
    s = normalize(q or "").strip("？?。！!，, ")
    if not s:
        return ""
    m = _DEF_Q_RE.match(s)
    if m:
        t = m.group(1).strip("的了")
        return t if len(t) >= 2 else ""
    m = _DEF_INTRO_RE.match(s)
    if m:
        t = m.group(1).strip("的了")
        return t if len(t) >= 2 else ""
    return ""


def oral_date_variants(q: str) -> list[str]:
    out: list[str] = []

    def _add(v: str) -> None:
        if v not in out:
            out.append(v)
        nv = normalize(v)
        if nv and nv not in out:
            # fts 里的正文是归一化过的（连字符被当标点换成空格），所以两种写法都得给：
            # 库里原文是「2026-12-05」，fts 索引里实际是「2026 12 05」。只给带横线的那种永远匹配不上。
            out.append(nv)

    now = datetime.now(timezone(timedelta(hours=8)))
    year = now.year
    for mm, dd in _DATE_CN_RE.findall(q or ""):
        try:
            m, d = int(mm), int(dd)
        except Exception:
            continue
        if not (1 <= m <= 12 and 1 <= d <= 31):
            continue
        _add("%04d-%02d-%02d" % (year, m, d))
        _add("%02d-%02d" % (m, d))

    # 2026-12-07（T-274）：相对日子也认。问「昨天的日记」「前天说了什么」时，
    # 人不会把日期敲出来，但库里标题写的就是 2026-12-06。只认明确的天偏移，不猜「上周」这种模糊说法。
    _qq = q or ""
    _offs: list[int] = []
    for pat, off in (
        (r"大前天", 3),
        (r"前天", 2),
        (r"昨天|昨日|昨儿", 1),
        (r"今天|今日|今儿", 0),
        (r"明天|明日", -1),
        (r"后天", -2),
    ):
        if re.search(pat, _qq):
            _offs.append(off)
    for _m in re.finditer(r"(\d{1,2})\s*天前", _qq):
        try:
            _offs.append(int(_m.group(1)))
        except Exception:
            pass
    for off in _offs:
        if 0 <= off <= 30:
            d0 = now - timedelta(days=off)
            _add(d0.strftime("%Y-%m-%d"))
            _add(d0.strftime("%m-%d"))
    return out

# W3-2026-12-05（B-168）：like 通道到底有没有在用索引，之前只能靠"快不快"猜。
# 这里埋三个计数器，每 200 次打一行，长期观察回退率与候选为空的频率。
_LIKE_STATS = {"idx": 0, "usable": 0, "fallback": 0, "cand_none": 0, "stale": 0, "used": 0,
               # 2026-12-07（T-285）：退回全表之后到底捞没捞着——用来判断这次退回值不值。
               "fb_hit": 0, "fb_empty": 0}
_LIKE_LAST = {"n": 0, "t": 0.0}


def _like_stat(k: str) -> None:
    _LIKE_STATS[k] = _LIKE_STATS.get(k, 0) + 1
    n = sum(_LIKE_STATS.values())
    now = time.time()
    # W3-2026-12-05（B-178b）：原每 200 次才打一行，真实流量下几小时不出声，
    # 容易被误读成"埋点没生效"。改成每 20 次、或距上次打印满 10 分钟且计数有变化就出一行。
    if n % 20 == 0 or (n != _LIKE_LAST["n"] and now - _LIKE_LAST["t"] >= 600):
        _LIKE_LAST["n"] = n
        _LIKE_LAST["t"] = now
        log.info("like channel stats: idx=%d usable=%d used=%d stale=%d fallback=%d cand_none=%d fb_hit=%d fb_empty=%d (n=%d)",
                 _LIKE_STATS["idx"], _LIKE_STATS["usable"], _LIKE_STATS["used"],
                 _LIKE_STATS["stale"], _LIKE_STATS["fallback"], _LIKE_STATS["cand_none"],
                 _LIKE_STATS.get("fb_hit", 0), _LIKE_STATS.get("fb_empty", 0), n)



# W3-2026-12-05（B-182）：白板来源可合并取。原来 client 只能给一个值，
# persona 要分别拉 short 与 short_qq 再各算一次耗时；这里允许 client 传逗号列表、
# 并新增 only_src/skip_src 两个白名单/黑名单参数（旧调用一行不改），
# 同时每条结果补一个 src 字段（= client 原值），调用方拿到就能自己分桶。
def _src_clause(client=None, only_src=None, skip_src=None):
    def _sp(x):
        return [t.strip() for t in str(x or "").split(",") if t.strip()]
    inc = _sp(only_src) or _sp(client)
    exc = _sp(skip_src)
    if not inc and not exc:
        return None, []
    parts, params = [], []
    if inc:
        parts.append("client IN (" + ",".join("?" * len(inc)) + ")")
        params.extend(inc)
    if exc:
        parts.append("client NOT IN (" + ",".join("?" * len(exc)) + ")")
        params.extend(exc)
    return " AND ".join(parts), params


def _mark_src(items):
    for it in items:
        it["src"] = it.get("client")
    return items

# 2026-12-11（待办四十五）：原来只有 8 种，而库里实际存在 21 种（storekit 之外的
# text.detect_kind 会产出 lesson/conclusion/diary/reading/pitfall/alert/task/...）。
# 这张表只用来生成 policy.kind_weight 的默认键（全 1.0），所以原来那 13 种等于
# 「取不到权重，落到 1.0 兜底」—— 行为一样，但谁想给某类单独加权，PUT 会 400。
# 现在补齐，默认仍是 1.0，排序行为不变。
KIND_LIST = (
    "fact", "preference", "rule", "identity", "procedure", "insight", "doc", "event",
    "note", "decision", "project", "reference", "status",
    "lesson", "conclusion", "diary", "reading", "pitfall", "alert", "task",
)

# 2026-12-11（待办四十六）：脚手架客户端的判定口径，从 api.py 里提出来共用。
# 起因：近 7 天 recall_trace 3016 条里 2513 条（83%）是 replay:dsh —— 回放测试客户端，
# 同一批问句反复打。任何"按 trace 统计各端使用/注入率/死知识"的口径，不剔除它就会读错
# （实测它一家 2 分钟打 158 次，把 p95 从 400 抬到 659）。
# 口径：前缀匹配，不是包含匹配 —— 真在用的 dsh 不能被 "replay" 子串误伤。
SCAFFOLD_PREFIX = ("replay:", "replay-", "eval", "probe", "s20-selfcheck",
                   # 2026-12-13（接手第一刀）：补两个一直在打的自测/探测端名。
                   # 依据是线上日志：慢检索成串出现时打头的是 smoke-test（上线冒烟 11 条）
                   # 与 chain-probe（persona 链路探测，curl/8.5.0），两条都属自测，
                   # 和 replay 一样不该算进「人真的在等多久」。
                   "smoke", "chain-probe")


def is_scaffold_client(cli: str | None) -> bool:
    """回放/评测/自测客户端：不计入"有效客户端"，也不该进使用率类统计。"""
    import re as _re
    c = (cli or "").strip().lower()
    if not c:
        return True                      # 没带端名的内部调用也不进总盘
    if c.startswith(SCAFFOLD_PREFIX):
        return True
    return bool(_re.match(r"^s\d+[a-z]?-", c))

# ---- 白板保留期（2026-11-29 主人拍板拉长，后收到半年）----
# 现状：主人原话 / 摘要留 4380 小时（半年），助手回复留 360 小时（15 天，见下）。
# 沿革：11-29 先从 72 小时拉到一年，之后按体量与用处收到半年；一年只在中间短暂生效。
# 理由见 short_add 的说明：长期库只有改写稿，原话只在白板里，过了窗口就永久消失。
SHORT_TTL_HOURS = 4380.0

# ---- 助手回复的保留期（2026-11-30，主人拍板）----
# 白板实测：助手回的话 889 条 / 9 万字，占全表 86% 的字数；主人说的话只有 562 条 / 1.4 万字。
# 助手回复的作用只是"让下一次对话接得上"，留半年没有意义，也不该抢主人原话的位置。
# 主人当场定：主人说的话、摘要（digest）留满半年，助手回复只留 15 天。
# 效果：稳态约 1.65 万条，低于容量线，半年才真正轮得到生效（改之前 63 天就被容量滚掉了）。
SHORT_TTL_HOURS_ASSISTANT = 360.0

# ---- 受保护区（2026-11-29）----
# 主人本人的事单独放 scope='owner'，不随遗忘、不随清库、不随合并消失。
# 为什么必须写在代码里而不是只打标记：11-28 那轮"只留硬规矩"的清库是直接写
# UPDATE memory SET state='deleted'，绕过了 forgetting 的 pinned 免疫——
# 实测 pinned=1 的「画像｜人物与生活基本面」照样被删掉了。标记挡得住引擎，挡不住 SQL。
PROTECTED_SCOPES = frozenset({"owner"})
PROTECTED_STATES = frozenset({"deleted", "archived", "superseded", "consolidated"})


def is_protected(row) -> bool:
    """该行是否属于受保护区。row 可以是 sqlite3.Row 或 dict。"""
    try:
        sc = row["scope"]
    except (KeyError, IndexError):
        try:
            sc = row.get("scope")
        except AttributeError:
            sc = None
    return (sc or "") in PROTECTED_SCOPES


# event 记忆的正文前缀：「[2026/11/16 23:50:08][free] 主人说：」
_EVENT_PFX = re.compile(r"^\[[^\]]*\]\s*(?:\[[^\]]*\]\s*)?主人说：\s*")


def event_body(text: str) -> str:
    """剥掉时间/来源前缀，得到用户原话正文（用于判断是不是短闲聊）。"""
    return _EVENT_PFX.sub("", text or "").strip()


# 纯语法字，算覆盖率前先滤掉：它们两边都有，会把覆盖率虚抬上去。
_NOSTOP_CHARS = set(
    "的了着过是在有和就不也都这那我你他她它咱们上下来去个把被让给对从向于而或与及"
    "吗呢吧啊呀哦嗯么什怎哪谁"
)


def kw_coverage(query: str, *texts: str) -> float:
    """查询里的实字，有多少真出现在了给定文本里（0~1）。

    只做集合求交，不看词序、不看频次——粗糙，但没有模型、便宜、可解释。
    它只服务一条窄路：给「正文极短且根本不沾题」的条目降权（见 short_vague_penalty），
    不参与通用排序，所以粗一点没关系。

    中文没有空格，这里故意不分词：硬切二元组会让「什么」「么材」这类碎片干扰判断，
    单字集合在"这条到底提没提到这个问题"上已经够用。
    """
    qs = {ch for ch in (query or "") if ch.strip() and ch not in _NOSTOP_CHARS}
    if not qs:
        return 1.0
    blob = "".join(t or "" for t in texts)
    if not blob:
        return 0.0
    return len(qs & set(blob)) / float(len(qs))


# 2026-12-05（T-1205-66）：词级覆盖率。
# kw_coverage 是"单字集合求交"，只要正文里散着问句的字就算覆盖，
# 于是"同主题但答非所问"的邻居条也能拿满分（实测 63 题里 24 道首位分差 <0.03，
# 大半就是这种情况）。这里改成词级：问句切 2 字以上的实词，看几个真出现在文本里。
_Q_STOP = {"什么", "怎么", "怎样", "如何", "多少", "哪些", "哪个", "哪里", "为什么",
           "我们", "你们", "他们", "一个", "这个", "那个", "可以", "应该", "需要",
           "现在", "时候", "以后", "以前", "还是", "就是", "没有", "有没", "是不",
           "问题", "情况", "东西", "事情", "知道", "告诉", "帮我", "请问"}


def term_coverage(query: str, *texts: str) -> float:
    """问句实词有多少真出现在文本里（0~1）。分词失败时退回单字覆盖率。"""
    try:
        ts = term_terms(query)
    except Exception:
        ts = []
    if not ts:
        return kw_coverage(query, *texts)
    return term_coverage_of(ts, *texts)


def term_coverage_of(ts: list[str], *texts: str) -> float:
    """同 term_coverage，但词表由调用方先算好——排序循环里逐条分词会把延迟抬上去
    （实测 p50 319→370ms、p95 400→596ms，就是因为每行都重切一遍问句）。"""
    if not ts:
        return 0.0
    blob = "".join(t or "" for t in texts)
    if not blob:
        return 0.0
    hit = sum(1 for t in ts if t in blob)
    return hit / float(len(ts))


def term_terms(query: str) -> list[str]:
    """问句里的实词（2 字以上、去问句腔与停用词），最多 12 个。"""
    q = (query or "").strip()
    if not q:
        return []
    try:
        from .text import segment_terms
        ts = segment_terms(q, minlen=2, stop=set(_Q_STOP))
    except Exception:
        ts = []
    out: list[str] = []
    for t in ts or []:
        t = (t or "").strip()
        if len(t) < 2 or t in _Q_STOP or t in out:
            continue
        out.append(t)
    return out[:12]


# 专有名词识别：英文串（型号、缩写、软件名）与 3 位以上数字串。
# 中文查询里这些词最容易被吃掉——jieba 会把 ComfyUI 切碎，向量模型对英文串
# 也常给出偏低的相似度。实测只给「ComfyUI」一个词，期望条只排第 4；给原题
# 原话才第 1。说明这类词在字面上本该是强信号，但现有通道没接住。
_PROPER_RE = re.compile(r"[A-Za-z][A-Za-z0-9._\-]{1,}|[0-9]{3,}")
# 2026-12-07（T-281）：「评测台自己的条」识别——标题在讲考卷/尺子/基线/判据这类
# 建库方法论，不是生活或设备事实。这类条正文长、术语密，几乎什么问句都能蹭到
# 字面和向量分，是短口语问句被抢第 1 的主要噪声源。
_EVAL_META_RE = re.compile(r"考卷|尺子|基线|判据|题面|评测|打分|检索|召回|搜不到|召不回|搜不着|原标题"
                           r"|闸|门槛|通道|词表|倒排|加成|置顶|补丁|折算|口径"
                           # 2026-12-07（T-284）：补「追到底/拖分/抢了位/抢答」这类复盘口径的标题词。
                           # 实测问「外部几端接进来了，千问通没通」，前 3 名是「Q56 追到底：答案本身语义
                           # 排不上，档案直查又抢了位」「三个拖分的问题…」「评测台自己的条会抢答生活问句」
                           # ——全是讲这题怎么查不到的笔记，标题里原来一个评测词都不沾，所以没被折价。
                           r"|追到底|拖分|抢了位|抢答|召回率")
# 问句自己提了这些词，说明要的就是方法论条，不许打折。
_EVAL_META_CUE_RE = re.compile(r"考卷|尺子|基线|判据|题面|评测|打分|评分|复现率|检索|召回|搜不到|召不回|搜不着|标题"
                               r"|闸|门槛|通道|词表|倒排|加成|置顶|补丁|折算|口径"
                               r"|追到底|拖分|抢了位|抢答|召回率")
# 2026-12-07（T-281）：调参类条的自述特征（标题里讲「加成/杠杆/权重/阈值」）。
# 这类条最爱吃「问时间/问路径」的标题加成，因为它标题里就写着「时间」「路径」。
_TUNE_META_RE = re.compile(r"杠杆|加成|权重|阈值|调参|标题加成")

# 2026-12-13（T-…）：问「现在还…吗」时，标题自己写着「旧状态」的条让一档。
# 起因：题库 90→100 后新增的时态题全排在第 2–4 位，且抢第一的都是同族的旧状态条——
#   「两边各有一台扫地机，扫的时间是一样的吗」→ 第 1 是「扫地机原计划（每天十点）」，
#   真答案「扫地机新时间（改到七点半）」在第 3；
#   「早先那台路由器，现在还挂着用吗」→ 第 1/2 是「路由器中间那代」「旧路由器退役」，
#   真答案「路由器型号（BE6500）」第 4；
#   「我原来设的每天十点扫地，现在还作数吗」→ 第 1 是「扫地机原计划」，gold「扫地机新时间」第 3。
# 机理不是排序 bug："原来/早先/还"这些词让向量与字面都更贴"旧状态"那条（sim 0.65–0.69 对 0.60），
#   而用户问"现在还…吗"要的是**现在那条**。所以只在这种问句上、只按标题判旧，压一档。
NOW_Q_RE = re.compile(r"(现在还|现在仍|现在到底|现在是否|现在怎么|如今|目前还|目前是|还作数|还算数|还有效|还能用|还能登|还在用|还挂着|还用着|还照|是不是还)")
# 标题里的「旧状态」标记。刻意只收明确写着过去/作废/中间态的词，不收「老」——
# 「老房子」「老母亲」这类跟时态无关，宁可漏压也不误伤。
OLD_STATE_TITLE_RE = re.compile(r"(原计划|原来|原本|原定|旧版|旧机|旧的路|退役|退场|中间那代|中间代|上一代|上一台|曾经|以前|早先|已换|已停用|已弃用|不再)")


def proper_noun_hits(query: str, *texts: str) -> int:
    """查询里的专有名词有几个真出现在给定文本里（大小写不敏感）。

    只数个数、不打分：乘数由 policy.proper_noun_boost 决定，默认 0 = 不启用。
    """
    toks = set(_PROPER_RE.findall(query or ""))
    if not toks:
        return 0
    blob = "".join(t or "" for t in texts).lower()
    return sum(1 for t in toks if t.lower() in blob)


_IDENT_RE = re.compile(r"[A-Za-z][A-Za-z0-9_\.\-]{2,}")
# 英文虚词：既不是标识符，也没有区分度
_IDENT_STOP = frozenset({
    "the", "and", "for", "how", "what", "why", "who", "when", "where", "you", "your",
    "can", "could", "would", "should", "this", "that", "with", "from", "have", "has",
    "does", "did", "are", "was", "were", "but", "not", "all", "any", "get", "set",
    "use", "using", "want", "need", "make", "take", "like", "just", "now", "yes",
    "ok", "please", "tell", "give", "show", "know", "think", "about", "there", "then",
})


def ident_terms(query: str, limit: int = 4) -> list[str]:
    """从问句里挑"像标识符"的英文词（下划线/点/连字符、全大写缩写、≥4 字母专名）。

    2026-12-04（W1-#051）新增。起因：问「… nightly_grow 成长段 …」时，
    fts 通道 OR 命中 891 条、目标条排第 185（bm25 让 dsh/persona/记忆 这些
    高频词赢了稀有词），LIKE 通道按"命中词数"排序又只认 1 词命中，两条腿都捞不到。
    而 `nightly_grow` 全库只有 8 条 —— 最稀有的词反而最没派上用场。
    这类标识符不会出现在口语问句里，天然高区分度，单开一路直查最省最准。
    中文问句子串不走这里：实测它命中的多是"以前问过同一句话"的记录，不是答案条。
    """
    out: list[str] = []
    for raw in _IDENT_RE.findall(query or ""):
        low = raw.lower().strip(".-")
        if len(low) < 3 or low in _IDENT_STOP or low.isdigit():
            continue
        looks_like_id = (
            "_" in low or "." in low or "-" in low
            or raw.isupper()
            or (low.isalpha() and len(low) >= 4)
        )
        if looks_like_id and low not in out:
            out.append(low)
    return out[:limit]


def split_chunks(text: str, cmin: int = 240, cmax: int = 400) -> list[str]:
    """按"小节 + 段落"切块：先剥 YAML 头、按标题分小节，再按长度装箱；过短块并进前一块。

    为什么不是简单按空行切：库里大量长文档是带 front matter 的记忆卡（`--- id: ... ---`），
    按空行切会把 id/时间戳切成独立的"块"，这些块里没有答案却参与向量匹配，
    实测会把"第几段讲什么"的题带偏。剥掉头、保留小节标题前缀，块才既有上下文又有细节。
    也不按定长硬切：中文定长切会把一句话劈两半，块向量就失去意义。
    """
    t = (text or "").strip()
    fm = re.match(r"^---\s*\n.*?\n---\s*\n", t, re.S)
    if fm:
        t = t[fm.end() :].strip()
    units: list[tuple[str, str]] = []
    head = ""
    for block in re.split(r"\n\s*\n", t):
        lines = [x for x in block.splitlines() if x.strip()]
        if not lines:
            continue
        first = lines[0].strip()
        body = block.strip()
        if re.match(r"^#{1,6}\s*", first):
            head = re.sub(r"^#{1,6}\s*", "", first).strip()[:40]
            body = "\n".join(lines[1:]).strip()
            if not body:
                continue
        if len(body) > cmax:
            for s in re.split(r"(?<=[。！？；!?;])", body):
                if s.strip():
                    units.append((head, s.strip()))
        else:
            units.append((head, body))
    out: list[str] = []
    buf = ""
    for head, u in units:
        piece = f"【{head}】{u}" if head else u
        if len(piece) > cmax:
            if buf.strip():
                out.append(buf.strip())
                buf = ""
            for i in range(0, len(piece), cmax):
                out.append(piece[i : i + cmax])
            continue
        if not buf:
            buf = piece
        elif len(buf) + len(piece) + 1 <= cmax:
            buf = buf + "\n" + piece
        else:
            out.append(buf.strip())
            buf = piece
    if buf.strip():
        out.append(buf.strip())
    merged: list[str] = []
    for c in out:
        if merged and len(c) < cmin and len(merged[-1]) + len(c) + 1 <= cmax * 1.3:
            merged[-1] = merged[-1] + "\n" + c
        else:
            merged.append(c)
    return [_squash_dup_heads(c) for c in merged]


def _squash_dup_heads(block: str) -> str:
    """块内同一个【小节标题】只留第一次。

    为什么（2026-12-04）：split_chunks 给每个段落都挂【小节标题】前缀，而同一
    小节下的列表项常被空行拆成十几个段落，装箱拼回同一块后前缀就重复十几次。
    实测 mem_210001fa0b6f4fbb 388 字里 12 个【它的做法】、【6. 明确放弃清单】
    517 字里 11 个；全库 70% 的块带 ≥2 个前缀。危害有三：前缀吃掉可观字数、
    列表项被切碎成十几字的孤片、块的向量被重复标题拉偏（同标题不同内容的块
    互相靠近）。
    每个前缀的「第一次出现」保留，之后同名的都剥掉，不同前缀照留——那些是
    必要的上下文标记。

    2026-12-04 晚（第二版）：第一版只看「块首那个前缀」的重复，实测漏掉 745 块
    （10.7%、约 2 万字符）——这些块的块首前缀只出现一次，重复的是块内另一个
    小节标题（典型形态：【错误码】开头，块内【上下文块模板】重复 4 次）。
    改成逐个前缀看之后，无重复的块仍逐字节不动（touched 标志保证）。
    """
    lines = block.split("\n")
    if not lines:
        return block
    seen: set[str] = set()
    kept: list[str] = []
    touched = False
    for ln in lines:
        m = re.match(r"^【[^】]{1,60}】", ln)
        if not m:
            kept.append(ln)
            continue
        head = m.group(0)
        if head not in seen:
            seen.add(head)
            kept.append(ln)
            continue
        # 同名前缀第二次起：只留正文，正文为空则整行丢弃
        rest = ln[m.end():]
        touched = True
        if rest.strip():
            kept.append(rest)
    # 没有任何重复时逐字节返回原块，保证「干净的块一个字节都不动」
    return "\n".join(kept) if touched else block


def _extract_json_array(text: str) -> list | None:
    """从模型回包里稳健地抠出第一个可解析的 JSON 数组（2026-12-05 / W3 B-174）。

    历史 bug：原来用 re.search 贪婪匹配「[.*]」取整段，贪婪匹配会把
    "第一批数组 + 后面又一段数组/带方括号的解释"整块吞进来，json.loads 直接
    "Extra data: line 3 column 1"。日志里 2026-12-04 22:42 / 23:04、12-05 06:56
    三次都是这个形状，后果是整批退回词表（知识句被当碎话丢掉）。
    现在按顺序试四种拿法：整段 → 去围栏 → 逐个 "[" 位置 raw_decode → 逐行对象拼装。
    """
    if not text:
        return None
    cands = [text]
    # 去 ```json 围栏
    t = re.sub(r"```[a-zA-Z]*", "", text).replace("```", "")
    if t != text:
        cands.append(t)
    for src in cands:
        s = src.strip()
        try:
            v = json.loads(s)
            if isinstance(v, list):
                return v
        except Exception:
            pass
        dec = json.JSONDecoder()
        idx = 0
        while True:
            i = s.find("[", idx)
            if i < 0:
                break
            try:
                v, end = dec.raw_decode(s, i)
                if isinstance(v, list) and v:
                    return v
                idx = i + 1
            except Exception:
                idx = i + 1
        # 逐行对象：模型有时输出 {"i":1,...}\n{"i":2,...}
        rows = []
        for ln in s.splitlines():
            ln = ln.strip().rstrip(",")
            if not ln.startswith("{"):
                continue
            try:
                o, _ = dec.raw_decode(ln)
                if isinstance(o, dict) and "i" in o:
                    rows.append(o)
            except Exception:
                continue
        if rows:
            return rows
    return None


def _truthy(v: Any, default: bool = True) -> bool:
    """policy 值经 PUT 落库后会变成字符串（"true"/"false"），不能直接用 if 判断。"""
    if v is None:
        return default
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in {"1", "true", "yes", "on"}


def _to_dict(row) -> dict[str, Any]:
    d = dict(row)
    for k in ("tags", "entities", "meta"):
        if k in d and isinstance(d[k], str):
            try:
                d[k] = json.loads(d[k])
            except Exception:
                d[k] = [] if k == "tags" else {}
    return d


# 2026-11-27（C03）：把判官改写前的原话（meta.raw）递出库之前，先过一道密钥形状检查。
# 只挡"密钥形状"，不挡手机号/地址/住址——那些是主人自己的话，脱敏了他就认不出自己了。
_KEY_SHAPES = (
    re.compile(r"sk-[A-Za-z0-9_\-]{10,}"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{12,}"),
    # 项目里真在用的密钥形状：mgw-xxxxxxxx、psn_ro_xxxx、mgw-xxxx
    re.compile(r"(?i)\b(?:sk|mgw|psn|api|tok|tkn|key)[-_][A-Za-z0-9_\-]{12,}"),
    re.compile(r"\b[0-9a-fA-F]{32,}\b"),
    re.compile(r"\b(?=[A-Za-z0-9_\-]{32,}\b)(?=[A-Za-z0-9_\-]*\d)[A-Za-z0-9_\-]+"),
)


def secret_shaped(text: str) -> bool:
    """像不像密钥。命中则不给原话，退回改写稿。"""
    s = text or ""
    return any(p.search(s) for p in _KEY_SHAPES)


# 2026-11-30：日常口语短问判定，用于关掉「重要度」通道。
# 起因：实测问「吃了没」，第 1 名是 importance=1.0 的规则条，它靠 important 通道
# 白拿 1/(rrf_k+16)≈0.048（占其总分约 22%），而这类问句要的是生活内容。
# 条件故意收紧：去标点后不超过 8 字、不含英文字母数字；长问句和专业问句一律不碰。
_CASUAL_STRIP = re.compile(r"[\s，。？！、,.?!~…·:：;；\"'“”‘’()（）]+")


def is_casual_query(q: str) -> bool:
    s = _CASUAL_STRIP.sub("", q or "")
    if not s or len(s) > 8:
        return False
    if re.search(r"[A-Za-z0-9]", s):
        return False
    return True


# 2026-12-11：**推进语**判定——「按待办清单继续优化」这类"让上一步接着做"的话，
# 本身不含任何可检索信息，但字面又全是常见词，会把三个通道一起带偏。
# 现场（生产快照库，2026-12-11 实测）：
#   - 同一句「按待办清单继续优化」在 raw_echo（原话旁路）里召回 3 条「继续工作」「按待办表继续」
#     这类完全不相关的流水条；
#   - 向量通道对「按待办工作继续」「按待办清单继续优化」「继续优化」返回的**前三条完全相同**
#     （都是泛内容条），说明这类问句的向量几乎不携带信息；
#   - 反而是字面通道把「记忆库优化待办清单」顶到了第 1。
# 所以处理方式：识别为低信息问句 → 压低向量/模糊（它们只会给泛条目）、抬高字面、
# 并关掉原话旁路。判据收紧：把推进词全部剥掉后，剩下的实义字不超过 3 个才算。
_CONT_WORDS = (
    "按照", "按着", "按", "照", "待办表", "待办清单", "待办", "清单", "任务表", "任务",
    "继续", "接着", "往下", "往前", "下一步", "接下来", "推进", "保持", "开始", "做下去", "干",
    "优化", "工作", "处理", "执行", "跑", "走", "来", "吧", "了", "的", "啊", "呀",
    "我们", "我们俩", "你", "我", "看", "看下", "看看", "着", "就", "再", "顺", "顺便",
)
_CONT_RE = re.compile("|".join(sorted(map(re.escape, _CONT_WORDS), key=len, reverse=True)))
# 只有这些词才算"真的在说接着做"的证据。上面那张表里还有「你/我/看/吧/了/的」这类填充词，
# 它们要参与"剥掉"，但不能当证据 —— 否则「你好」「我多重」都会被判成推进语（实测两者都是 True）。
_CONT_CUES = (
    "按照", "按着", "按", "照", "待办表", "待办清单", "待办", "清单", "任务表",
    "继续", "接着", "往下", "往前", "下一步", "接下来", "推进", "保持", "做下去",
    "优化", "顺便", "顺", "接着干",
)
_CONT_CUE_RE = re.compile("|".join(sorted(map(re.escape, _CONT_CUES), key=len, reverse=True)))


def is_continuation_query(q: str) -> bool:
    """是不是「接着做」这类低信息推进语。只用于压低泛通道，不改判分名次以外的东西。"""
    s = _CASUAL_STRIP.sub("", q or "")
    if not s or len(s) > 16:
        return False
    # 2026-12-11（R6）：必须先真含一个推进词。
    # 起因：只说"剥掉推进词后剩 ≤2 字"这一条时，「某人」「米团」这种两字名字也被判成推进语，
    # 于是向量被压、cont 通道打开 —— 问「某人」第 1 名给的是「记忆库优化待办清单（12-10 晚）」。
    # 短问句不等于"接着做"，先看有没有那个"接着"。
    if _CONT_CUE_RE.search(s) is None:
        return False
    rest = _CONT_RE.sub("", s)
    rest = re.sub(r"[，。？！、,.?!~…·:：;；\"'“”‘’()（）]+", "", rest)
    # 阈值定 2：实测「继续优化记忆库」剥完还剩「记忆库」3 字，那是在说具体对象，
    # 不能当推进语；而「按你的想法继续」剩「想法」2 字，仍属"你定方向"的低信息话。
    if len(rest) > 2:
        return False
    # 剩下的必须是纯口语/虚词：出现英数或路径说明还是在问具体东西
    if re.search(r"[A-Za-z0-9/\\:_\-]", rest):
        return False
    return True



# 2026-12-05：运维域（scope ops:*）按需放开的词表。
# 这些词出现，说明问的是"这套记忆库怎么维护"，此时 ops 经验才该参与检索；
# 否则 638 个块 + 664 条经验会把私人口语问答的槽位顶掉（12-04 已验证的坑）。
_OPS_GATE_TERMS = (
    "记忆库", "mnemo", "召回", "检索", "向量", "embedding", "dedupe", "去重",
    "inbox", "待审", "policy", "策略键", "快照", "备份", "恢复演练", "容器",
    "docker", "端口", "7788", "7790", "inject", "scope", "令牌", "乱码", "编码",
    "重建门", "迁移", "体检", "尺子", "联想边", "写库", "入库", "存库", "问号", "系统知识", "系统经验", "知识地图", "踩过", "坑", "怎么查",
    # 2026-12-05（T-1205-134）：补 6 个词。实测尺子题「magpie 的模型和路由配置应该在哪改」
    # 因为「配置」不在词表、ops: 门没开而查不到运维台账；真实问句 40 条零新增开门，误伤为 0。
    "配置", "config", "环境变量", "挂载", "台账", "登记",
)


def _ops_gate_hit(q: str, policy: dict) -> bool:
    """问句是否在问"这套系统自己的运维"。policy.ops_gate_terms 可覆盖默认词表。"""
    try:
        terms = policy.get("ops_gate_terms")
        # 2026-12-06（T-1205-165）：policy 表里存的是 JSON 字符串，不是 list。
        # 不解析就永远回退默认词表，等于 PUT 白写。
        if isinstance(terms, str):
            try:
                import json as _json
                terms = _json.loads(terms)
            except Exception:
                terms = None
        if not isinstance(terms, (list, tuple)) or not terms:
            terms = _OPS_GATE_TERMS
        ql = (q or "").lower()
        return any(str(t).lower() in ql for t in terms if t)
    except Exception:
        return False


# 2026-12-08（T-407）：外挂笔记（scope=ext:*，529 篇文档 + 7234 个块）的按需放开词表。
# 12-05 定的规矩是"默认排除、要查笔记显式传 true，由调用侧按问句判断"——
# 但调用侧（persona 每轮回话）从来没做这个判断，等于 230 万字节工作笔记对默认检索彻底隐形。
# 实测：问「重排在 NAS 上被算死」（正文原句就在块里），k 拉到 200 一条都不出现。
# 现在把"调用侧该做的判断"补在服务端，所有客户端一起受益；词表太激进可以改 policy 或关开关。
_EXT_WANT_TERMS = (
    "方案", "笔记", "台账", "验收单", "验收命令", "草案", "周报", "复盘",
    "设计稿", "施工图", "报价单", "清单", "文档", "资料", "那篇", "这篇",
    "写的", "整理", "记录里", "报告里", "以前记", "之前记",
)


def _ext_want(q: str, policy: dict) -> bool:
    """问句是否在找"以前存下来的笔记/方案"，而不是随口聊天。

    policy.ext_auto_gate=0 可整体关掉（回到 12-05 的"永远排除"）；
    policy.ext_want_terms 可覆盖词表。
    """
    try:
        if str(policy.get("ext_auto_gate", 1)).lower() in ("0", "false", "off", "no", ""):
            return False
        terms = policy.get("ext_want_terms")
        if isinstance(terms, str):
            try:
                import json as _json
                terms = _json.loads(terms)
            except Exception:
                terms = None
        if not isinstance(terms, (list, tuple)) or not terms:
            terms = _EXT_WANT_TERMS
        ql = (q or "").lower()
        return any(str(t).lower() in ql for t in terms if t)
    except Exception:
        return False

# S1（T-429 P2-3）：显式导出，含下划线私有名，供 store.py 星号导入
#
# 2026-12-11（R2 写、R4-2 收窄）：这张表的读法
# 1. 它仍然导出一批 stdlib 名（json/time/re/Any/np/datetime…），因为历史上 5 个 mixin
#    全靠 `from .storekit import *` 拿名字。现在每个模块已显式 import 常用的那几个，
#    新代码也请自己写 import，别靠这里漏。
# 2. R4-2 已把表从 121 个名字收窄到 97 个：只留 maint_ops/search_ops/short_ops/store/
#    write_ops 实际用到的并集（24 个没用到的已移除，仍可在 git 历史里查到）。
#    以后某个 mixin 要用新名字，请**在 import 行显式写**，别再往这张表里加——
#    加了就等于把'这个模块依赖 storekit 的什么'这件事重新藏起来。
# 3. 下方按用途分三段：stdlib 兼容重导出 / 常量与正则表 / 工具函数与类。
__all__ = [
    # ---- stdlib 兼容重导出（历史包袱，新增代码不要用） ----
    'Any', 'Iterable', 'datetime', 'hashlib', 'json', 'math', 'np', 'os', 're', 'threading',
    'time', 'timedelta', 'timezone', 'urllib', 'uuid',
    # ---- 常量、正则、词表（大写下划线名） ----
    'BAN_Q_RE', 'BAN_TITLE_RE', 'FACT_VALUE_Q_RE', 'FIX_Q_RE', 'FIX_TITLE_RE', 'INCIDENT_TITLE_RE',
    'KIND_HALF_LIFE', 'KIND_LIST', 'LIKE_STOP', 'PATH_TITLE_RE', 'PROFILE_NO_ANSWER_ATTRS',
    'PROTECTED_STATES', 'QUERY_SYNONYMS', 'RAW_QUOTE_Q_RE', 'RECOVER_Q_RE',
    'RECOVER_VERIFY_CUE_RE', 'RECOVER_VERIFY_TITLE_RE', 'SELF_IMPLIED_ATTRS', 'SELF_REF_CUE_RE',
    'SELF_SUBJECTS', 'SHORT_TTL_HOURS', 'SHORT_TTL_HOURS_ASSISTANT', 'VALUE_Q_RE', 'WHEN_Q_RE',
    'WHEN_TITLE_RE', 'WHEN_TITLE_STRONG_RE', '_EVAL_META_CUE_RE', '_EVAL_META_RE', '_Q_STOP',
    '_TUNE_META_RE', '_ext_want', '_extract_json_array', '_like_stat', '_line_overlap',
    '_mark_src', '_ops_gate_hit', '_src_clause', '_to_dict', '_truthy',
    # ---- 工具函数与类 ----
    'Database', 'Embedder', 'LargeReranker', 'Settings', 'asked_attrs', 'attr_in_query', 'climb',
    'clip', 'confidence_for_source', 'content_hash', 'decayed', 'detect_kind', 'event_body',
    'extract_entities', 'fts_query', 'half_life_for', 'half_life_map', 'has_negation',
    'ident_terms', 'identity_topic', 'is_continuation_query', 'is_casual_query', 'is_protected', 'kw_coverage', 'l2norm',
    'log', 'mprofile', 'normalize', 'now_iso', 'oral_date_variants', 'pack', 'proper_noun_hits',
    'qexpand', 'recency_factor', 'redact_credentials', 'rule_verdict', 'score_importance',
    'secret_shaped', 'segment_terms', 'split_chunks', 'subject_in_query', 'term_coverage_of',
    'term_terms', 'unpack',
]

# T-429 P4-1：数值守卫。两条文本各自带数字、且数字集合不一致时，
# 判为「不是同一条事实」（68.2 与 68.5 是两次不同的读数），不允许近似去重合并。
_NUM_TOK = re.compile(r"[-+]?\d+(?:\.\d+)?")


def _num_set(text: str) -> set[float]:
    """抽出文本里的全部数字（按数值归一，68/68.0 视为同一个）。"""
    out: set[float] = set()
    for tok in _NUM_TOK.findall(text or ""):
        try:
            out.add(round(float(tok), 6))
        except Exception:                       # noqa: BLE001  怪数字不参与判定
            continue
    return out


def num_conflict(new_text: str, old_text: str) -> bool:
    """数值冲突：双方都有数字、且数字集合不同 → True（此时不该合并）。"""
    a = _num_set(new_text)
    b = _num_set(old_text)
    if not a or not b:
        return False
    return a != b
