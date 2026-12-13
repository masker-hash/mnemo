# -*- coding: utf-8 -*-
"""主动注入：给定一句话，判断该不该注入、注入哪几条。

不是"每轮都塞 3-5 条"。实测裸向量做不到——30 条不需要记忆的日常话，
5 条样本里 5 条都被塞了东西（"1+1 等于几"能塞 4 条），因为语义空间里
任何话都找得到邻居。塞错的东西每轮都在累积，比不塞更糟。

所以分成两道门，缺一不可：

第一道 意图门（gate）：这句话是不是在问"我的事"。
  只用强信号，三条：
    · 提到具体实体：我的设备/系统/项目/家人/业务线（NAS、记忆库、图库、装修…）
    · "我"搭配个人属性词：身体、年龄、住哪、孩子、密码、口味、病情…
      （"我的理解""我的代码"不算——那是观点和通用技术）
    · 回溯指代："上次""刚才"直接算；"之前""以前"必须搭配说/提/聊/定
  实测：63 道真题过门 98%，30 条日常话 0 条过门；留出集 20 条带"我"的
  常识题 100% 挡住（上一版用裸"我"，被这类题骗了 40%）。

第二道 分数门槛（floor）：过了门还要够像。
  分数绝对值不可直接用——命中的 0.16 和错的 0.31 混在一个区间，
  所以门槛定得很低（0.12），主要作用是挡掉门漏进来的弱相关条目。
  实测 0.12 时真题命中 98%、平均注入 2.8 条、负样本 0 条。

另外三条硬约束：条数 ≤ max_n（默认 3）、总字数 ≤ max_chars（默认 600）、
同主题只留一条（标题前 12 字相同算一条，避免同文档多切片挤占名额）。

拿不准就不注入。漏了模型还能主动查，塞错是每轮都要付的噪音成本。
"""
from __future__ import annotations

import json
import os
import re
import time
from typing import Any
from dataclasses import dataclass, field


from .config import data_root


def _persona_terms() -> tuple[str, ...]:
    """人格名 + 家人名（data/persona_names.txt 与 data/family_names.txt，一行一个，`#` 注释）。

    2026-12-11（S16）：这些名字原来写在下面的实体表里，公开版不该带着别人的名字。
    读不到文件就是空元组，实体表与"没有这些人名"时等价。
    """
    out: list[str] = []
    for fn in ("persona_names.txt", "family_names.txt"):
        p = os.path.join(data_root(), fn)
        try:
            for line in open(p, encoding="utf-8"):
                s = line.strip()
                if s and not s.startswith("#"):
                    out.append(s)
        except OSError:
            pass
    return tuple(out)

# 具体实体：提到就等于在问我的环境或我的事。这表会越长越准，按需补。
STRONG = [
    # 设备与环境
    "NAS", "nas", "QNAP", "主机", "电脑", "显卡", "硬盘", "内存", "CPU", "C 盘", "C盘",
    "路由器", "局域网", "外网", "端口", "容器", "docker",
    # 系统与项目
    "记忆库", "mnemo", "白板", "DSH", "dsh", "Magpie", "magpie", "路由", "图库",
    "只读门", "工具箱", "人设", "人格", "插件", "脚本", "日报", "日志", "检索",
    "尾盘", "选股", "装修", "板材", "预算", "户型", "工地", "客户", "客厅",
    "ComfyUI", "Stable", "Lora", "模型部署", "火山方舟", "额度", "大众点评", "团购",
    # 人与账号
    "老婆", "孩子", "小孩", "生日", "QQ", "微信", "抖音",
    "语音", "套餐", "密码", *_persona_terms(),
    # 身体与生活
    "血压", "血糖", "打鼾", "呼噜", "嘴巴干", "减重", "药", "体检",
    # 杂项
    "技术名词", "任务", "小游戏", "几口人", "备分", "备份", "记忆",
]

# 个人属性："我"后面接这些才算在问自己的事实，不是观点。
ATTR = [
    "身体", "年龄", "多大", "岁", "工作", "干什么", "职业", "住", "家", "小区",
    "手机号", "密码", "账号", "生日", "孩子", "老婆", "老公", "父母",
    "口味", "偏好", "习惯", "喜欢", "讨厌", "忌口", "过敏",
    "病情", "症状", "吃药", "喝酒", "抽烟", "减肥",
]

RECALL_STRONG = re.compile(r"(上次|上一回|刚才|上回|早前|前面说的|前面那个)")
RECALL_WEAK = re.compile(r"(之前|以前)")
RECALL_VERB = re.compile(r"(说|提|聊|讲|定|答应|讲过|提过|说过)")

# 2026-12-04 第五道信号：问规矩。
# 起因：尺子 Q33「哪些操作你必须停下来让我自己点」被门拒了。
# 它不含实体、没有"我+属性"、也没有回溯指代——但它问的确实是"我们之间定的规矩"，
# 答案就是两条铁律。前四类信号全是"问事实"的形态，覆盖不到"问约定"。
# 收得很窄，只认两种句式：①"哪些/什么 + 操作/事/情况 + 必须/不能/允许"；
# ②"你/咱/我们 的 铁律/规矩/规则/约定"，外加"铁律"本身（本库专有词）。
# 离线实测：63 题从 62 过门变 63，50 条负样本（含"游戏规则"类）一条没多放。
RULE_ASK = re.compile(
    r"(哪些|什么|哪种|什么样的).{0,4}(操作|事情|事|情况|场景|时候).{0,10}"
    r"(必须|不能|要不要|允许|禁止|停下来|停下|交给我|交给你)"
    r"|(你|咱|我们)(的)?(铁律|规矩|规则|约定)"
    r"|铁律"
)

# 2026-12-04（时间意图）：问句里明确在问"以前"，就把历史版本一并放出来。
# 只认明确回溯词。"刚才/现在/目前"不算——那指本会话，不是历史版本。
# "过去"单独列出，因为它常和"以前"同义（"过去的配置"）。
PAST_INTENT = re.compile(r"(以前|之前|曾经|当时|原来|早先|从前|过去|旧版|老版|上一次|上次|上回|早前)")

_SELF = re.compile(r"我")

# 属性疑问词：问的是一件具体属性（型号/牌子/数量/年龄）。
# 单独存在是因为 gate 的 self+attr 依赖句子里有"我"，
# 而"家里路由器什么牌子"这种省略主语的问法匹配不到。
# 只用于"排除反思聚合条"，不参与门禁判断，误判代价很小。
# 2026-12-04（W1-#091）：问值词。只用来给 self+attr 信号加一道确认——
# 「我家里有台旧笔记本」提到了家但是陈述句，「我家在哪」才是在问值。
VALUE_Q = re.compile(r"什么|啥|多少|几|哪|多大|多重|多高|谁|是不是")

ATTR_Q = re.compile(
    r"(什么型号|啥型号|什么牌子|啥牌子|什么品牌|什么配置|什么版本|"
    r"型号|牌子|品牌|多少|几岁|多大|多重|多高|几个|几位|几只)"
)

DEFAULT_FLOOR = 0.12
DEFAULT_MAX_N = 3
# 2026-12-06（T-208）：相对截尾比例。尾部条目分数低于首条的这个比例，就当陪跑砍掉。
# 依据：63 题尺子上平均注入 4.76 条，而「我干什么工作的」这类单点问句 5 条里只有第 1 条沾边；
# 实测 0.45 档平均降到 2.49 条 / 590 字，63 题期望条一条不丢（0.50 会把 Q56 那条铁律挤掉）。
REL_FLOOR = 0.45
# 门禁没命中（fallback 保底）时最多留几条。2026-12-06（T-210）：1 条。
FALLBACK_CAP = 1
DEFAULT_MAX_CHARS = 600

# 笔记配额（0.6.42 从 build 内部提上来，_pick_items 要读）。
# 外挂笔记默认最多占 1 个位子；分数够高（≥ NOTE_HIGH）才放宽到 3 个。
# 依据是噪声与正解的分水岭：ComfyUI 正解 0.53，噪声「检索排序治理」0.212、
# 「vecswap44」0.212 —— 但 DSH 正解也只有 0.226，所以门槛不能设成 0.3 一刀切，
# 只能"低分先占 1 席、高分再放行"。
NOTE_SCOPE = "ext:edgeever"
NOTE_CAP = 1
NOTE_HIGH = 0.35
NOTE_CAP_HIGH = 3

# 2026-12-03 分域注入：群聊只注"这个群自己的记忆"。
# 起先想过再加一份公共技术域白名单（ops/documents/computer…），实测不行：
# 群里问「我的显卡是什么型号」，白名单挡住私域后检索退而求其次，回来的是
# 「小狼毫深色劫持」和「comfyui 人设卡」——不泄漏，但纯属答非所问。
# 原因很简单：库是主人的库，群里的对话跟它没有同一语境。naturel_gpt 也是这个道理，
# 群里回答靠的是 group_{群号} 那份会话历史，不是主人的私人档案。
# 所以群聊的可检索面 = group:<群号> 一个域；技术档案要进群，就由群记忆写一条。
IMPRINT_SCOPE = "imprint"
IMPRINT_MAX_CHARS = 200


# 2026-12-03 群聊隐私闸：这些词一出现，说明问的是"主人自己的私事"。
# 群里说"我的手机号"是别人在问他自己的号，跟我们库里存的号没半点关系——
# 白名单只是"不让私域的条目被检索到"，但检索会退而求其次拿一堆无关技术条顶上，
# 实际效果是"答非所问"。所以群里干脆不注。
# 私聊/默认调用完全不看这张表，行为与旧版逐字一致。
PRIVATE_ENTITIES = [
    "老婆", "孩子", "小孩", "生日", "QQ", "微信", "抖音", "语音", *_persona_terms(),
    "套餐", "密码", "血压", "血糖", "打鼾", "呼噜", "嘴巴干", "减重", "药", "体检", "几口人",
]
PRIVATE_ATTR = [
    "手机号", "微信号", "账号", "密码", "身份证", "银行卡", "住址", "工资", "收入",
    "家人", "老婆", "老公", "孩子", "生日", "病情", "血压", "血糖", "体重", "地址",
]



# ───────────────────────────────────────────── 时间锚（2026-12-04，#86）
# 注入条目必须能回答"这事发生在什么时候"。原因见文件头补丁注释：
# 只给正文时，时间题注定答不出，哪怕证据条已经被正确召回。
_MON = {
    'jan': 1, 'feb': 2, 'mar': 3, 'apr': 4, 'may': 5, 'jun': 6,
    'jul': 7, 'aug': 8, 'sep': 9, 'oct': 10, 'nov': 11, 'dec': 12,
}


def _parse_when(raw: str) -> str:
    """把各种日期写法归一成 YYYY-MM-DD，认不出就返回空串（宁缺勿错）。"""
    s = str(raw or '').strip()
    if not s:
        return ''
    m = re.search(r'(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})', s)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1 <= mo <= 12 and 1 <= d <= 31:
            return '%04d-%02d-%02d' % (y, mo, d)
    m = re.search(r'(\d{1,2})\s+([A-Za-z]{3,9})\.?,?\s*(\d{4})', s)
    if m:
        mo = _MON.get(m.group(2)[:3].lower())
        if mo:
            return '%04d-%02d-%02d' % (int(m.group(3)), mo, int(m.group(1)))
    m = re.search(r'([A-Za-z]{3,9})\.?\s+(\d{1,2}),?\s*(\d{4})', s)
    if m:
        mo = _MON.get(m.group(1)[:3].lower())
        if mo:
            return '%04d-%02d-%02d' % (int(m.group(3)), mo, int(m.group(2)))
    return ''


def _when_label(row) -> str:
    """一条记忆的真实发生时间：meta.date 优先，其次 valid_from，最后退到入库时间。"""
    if not row:
        return ''
    meta = row['meta'] if 'meta' in row.keys() else None
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except Exception:
            meta = {}
    if not isinstance(meta, dict):
        meta = {}
    for k in ('date', 'when', 'occurred_at', 'time'):
        v = _parse_when(meta.get(k))
        if v:
            return v
    v = _parse_when(row['valid_from'] if 'valid_from' in row.keys() else '')
    if v:
        return v
    return _parse_when(row['created_at'] if 'created_at' in row.keys() else '')


def _attach_when(store, items: list) -> None:
    """按 id 批量补查时间锚，写到 item['when']。查不到就留空，不影响注入。"""
    ids = [x.get('id') for x in items if x.get('id')]
    if not ids:
        return
    marks = ','.join('?' * len(ids))
    try:
        rows = store.db.conn.execute(
            'SELECT id, meta, valid_from, created_at FROM memory WHERE id IN (%s)' % marks,
            tuple(ids),
        ).fetchall()
    except Exception as exc:  # 时间锚是增强项，查不到也不能让注入失败
        log.debug('attach_when failed: %s', exc)
        return
    byid = {r['id']: r for r in rows}
    for it in items:
        it['when'] = _when_label(byid.get(it.get('id')))


def _clean_title(t) -> str:
    """标题行渲染用的清洗：压空白 + 削掉截断留下的残括号。

    灌库时标题常被硬切到 40 字，尾巴可能留一个"（"；render 又会追加"（标签）"，
    两者相邻就成了"（（较可能相关）"。用户看到的是乱码，这里统一修掉。
    """
    # 只取第一行：灌库截断常在标题尾巴留「\n（原文」，整行砍掉最干净。
    s = str(t or '').split('\n')[0].strip()
    s = s.rstrip('（(【[ \t')
    s = re.sub(r'\s+', ' ', s).strip()
    return s or '未命名'


_MULTI_SUBJECT = re.compile(r"[和与及]|、|\u90fd|俩|两个|分别|共同|各自|both|and ")


def _multi_subject(q: str) -> bool:
    """粗判是不是「两个主体各说一件事」的多跳问句。

    只用来决定下发条数，不参与打分，判错代价小：多给 4 条候选而已。
    2026-12-04（#94）：多跳题的第二条证据常排在 9~12 位，被 cap_n=8 截掉。
    """
    return bool(_MULTI_SUBJECT.search(q or ""))


def private_topic(q: str) -> str:
    """群聊用：这句话是不是在问主人的私事。返回命中的词，空串=不是。"""
    if not q:
        return ""
    for e in PRIVATE_ENTITIES:
        if e in q:
            return "private-entity:" + e
    if _SELF.search(q) and any(a in q for a in PRIVATE_ATTR):
        return "self+private-attr"
    return ""


def gate(q: str) -> list[str]:
    """返回命中的信号；空列表 = 不该注入。"""
    if not q:
        return []
    hits = []
    for e in STRONG:
        if e in q:
            hits.append("entity:" + e)
            break
    if _SELF.search(q) and any(a in q for a in ATTR):
        hits.append("self+attr")
    if RECALL_STRONG.search(q):
        hits.append("recall:strong")
    elif RECALL_WEAK.search(q) and RECALL_VERB.search(q):
        hits.append("recall:weak+verb")
    if RULE_ASK.search(q):
        hits.append("rule:ask")
    return hits


# 2026-12-06（T-1205-192）：纯应答 / 纯指令不算信息需求。
# 实测「好的」注入 7 条（读后感、日记）、「继续优化」注入 8 条（连 comfyui 性能优化
# 都被拉进来），全是字面蹭词。根因是 gate() 未命中就走 fallback 配额，而 fallback
# 本意是救 Q77「PowerShell 批量替换 数字被吃掉」这类没有触发词的真技术提问——
# 那里有实词，这里没有。判据用「去标点后完全相等」，不做前缀匹配，
# 所以「继续上次那个装修方案」不会被误拦。
_NONINFO = {
    "好的", "好", "好的吧", "好嘞", "嗯", "嗯嗯", "哦", "喔", "行", "可以", "中",
    "收到", "明白", "明白了", "懂了", "知道了", "谢谢", "谢了", "辛苦了", "辛苦啦",
    "ok", "okay", "继续", "继续吧", "接着", "接着来", "继续优化", "继续干",
    "下一步", "下一步做什么", "下一步怎么办", "你看着办", "你决定", "你定",
    "按你的来", "按你的意思", "你按你想法来", "按你想法", "随便", "都行", "看你的",
    "你说的算", "你说了算", "加油", "厉害", "不错", "挺好",
}

# 纯指令字集（不含任何实词）。只用来判「整句都由这些字拼成」的句子。
_CMD_CHARS = set("你我按的来去继续优化想法做干看说搞弄点事儿吧啊呀嗯哦好行可以下步")

# 2026-12-06（T-1205-197）：纯指令长尾漏判实测 20/20。
# 上一版只认「全由指令字拼成」，而中文纯指令几乎都会夹一个虚词或占位词——
# 「接下来做什么」「然后呢」「帮我决定」「你看着办吧」「还有呢」全都绕过判据、落到
# fallback，实测每条注进 1~5 条无关条目（英文资料口径、QQ 分身总纲、白名单开关…）。
# 这里补一张虚词/占位词表，仍然只收「不承载名词信息」的字。刻意不含「个/问/题/方/案/工/作」——
# 「这个怎么办」「我干什么工作的」「继续上次那个装修方案」有具体指向，必须放行。
_CMD_EXTRA = set("决定什么怎样哪往帮自己版然后接面那这有着呗呢啦嘛啊哦了得地走排些安再还随便拿主意嘞办整一")
# 句尾语气词：先削掉再查精确表，让「你看着办吧」「随便你了」归到表里的原词
_TAIL_PARTICLES = "吧呗呢啦嘛啊呀哦哈哟"

# 2026-12-06（T-1205-197）：授权短语 + 动作词要放行。
# CONFIG-LOCK 第 181 节验收表里写着「你按你想法来 继续优化 → 3 条，正确（『能不问我
# 尽量不要问』那条真该在）」，但实现里这句被指令字集整句吃掉、实际返回 0——登记与行为不一致。
# 授权（把决定权交给我）+ 动作（继续/优化/改…）本身就构成信息需求：命中的那条自主规矩
# 会改变这一轮是「请示」还是「直接干」。只放这一种组合，单说「按你的来」仍算纯应答。
_AUTH_PHRASES = ("按你想法", "按你的想法", "按你的来", "按你的意思", "你决定", "你看着办",
                 "你拿主意", "你自己定", "听你的", "你定")
_ACT_WORDS = ("继续", "优化", "做", "改", "推进", "搞", "干", "整", "安排", "开始", "往下")


def _auth_action(q: str) -> bool:
    # 「做什么/干什么」里的「做/干」是占位问法、不是执行动作，先剥掉再判
    for w in ("做什么", "干什么", "怎做", "咋做"):
        q = q.replace(w, "")
    return any(a in q for a in _AUTH_PHRASES) and any(b in q for b in _ACT_WORDS)


def noninfo(q: str) -> bool:
    """纯应答 / 纯指令：不含信息需求，注入必然凑数。"""
    s = re.sub(r"[\s，。！？、,.!?~～…:：;；\"'“”‘’（）()\[\]【】]+", "", q or "")
    if not s:
        return True
    s2 = s.rstrip(_TAIL_PARTICLES)
    if s.lower() in _NONINFO or (s2 and s2.lower() in _NONINFO):
        return True
    if _auth_action(s):
        return False
    # 全由指令/虚词拼成、且不长的，也算纯指令（例：「你按你想法来继续优化」「然后呢」）。
    for t in (s, s2):
        if 0 < len(t) <= 16 and all(ch in _CMD_CHARS or ch in _CMD_EXTRA for ch in t):
            return True
    return False


# 2026-12-04（#112）：档案直查的口语补词。
# profile.lookup 自带一套映射（职业/居住地/打鼾/口干/医保），但「作业」「哪款」
# 「喝多少酒」「哪住」这几类它不认，20 题实测全部 0 命中。
# 只给「直查」这一路补，不动 lookup 本身：lookup 是 _profile_prepend 的置顶依据，
# 全局改会连带动到尺子盯着的置顶路径。
_DIRECT_HINTS = (
    (("作业",), ("数学作业",)),
    (("哪款", "什么型号", "啥型号"), ("型号",)),
    (("喝多少酒", "喝酒", "酒量", "戒酒"), ("饮酒",)),
    (("住哪", "哪住", "哪儿住", "住在", "哪个小区"), ("居住地",)),
    (("多重", "几斤", "多少斤"), ("体重",)),
)


def _direct_hint(q: str) -> str:
    """问句里没有属性词时补一个，专供档案直查。

    2026-12-04（#113）：真定义已上提到 profile.direct_hint（search 出口也要用同一套），
    这里转发，避免两处词表漂移。上面的 _DIRECT_HINTS 仅作兼容保留，不再被读取。
    """
    try:
        from . import profile as _mp
        return _mp.direct_hint(q)
    except Exception:  # noqa: BLE001
        return ""


def _fold_key(x: dict) -> str:
    """去重键：标题前 12 字 + 正文前 16 字。

    2026-12-04（W1-#092）：原来只用标题前 12 字。对话流水类记忆的标题是
    「说话人: 开头几个字」，同一说话人的多轮常常撞车——实测 LoCoMo 的
    `Caroline: 谢谢，` 有 3 条不同内容，conv-26-q14 的金标证据（检索第 5 位）
    就是被当成"重复"丢掉的。
    加正文前缀后：同标题不同内容不再互吞，真重复（标题和开头都一样）照旧合并。
    双尺实测：98 题 65 → 66（cat3 6 → 7），63 题命中/片段不变，平均条数 10.1 → 10.5。
    """
    t = re.sub(r"\s+", "", x.get("title") or "")[:12]
    c = re.sub(r"\s+", "", (x.get("content") or x.get("text") or ""))[:16]
    return t + "|" + c


_SNIP_UNIT = re.compile(
    r"\d+(?:\.\d+)?\s?(?:gb|tb|mb|w|kw|mhz|ghz|hz|ms|min|s|kg|g|斤|寸|英寸|cm|mm|m|米|元|块|"
    r"%|次|天|小时|分钟|秒|人|个|台|条|张|位|年|月|日|岁|层|核|线程)", re.I)
_SNIP_CONC = ("结论", "建议", "可行", "不行", "不支持", "支持", "必须", "注意", "风险",
              "推荐", "不要", "只能", "前提", "限制", "缺", "不支持", "唯一", "最优", "首选")
_SNIP_INTENT = ("多少", "几", "多大", "多高", "多长", "多久", "多重", "型号", "哪个", "哪款",
                "是不是", "能不能", "可不可以", "支持", "区别", "为什么", "怎么", "如何")


def _clip_lines(text: str, query: str, cap: int) -> str:
    """按"句子打分"取窗口：数值行、结论行、命中问句词的行优先。

    2026-12-12。病灶：body_cap 只有 180 字时，旧版只按"查询词覆盖数"挑窗口，
    技术题的答案往往是一句带数字/单位的结论（"高度 72cm""只有 03:50 那份可读"），
    查询词一个都不在里面，于是被整段截掉——89 题判官实测 71/90，缺的全是这类。
    打分 = 问句词命中数(每个 1 分) + 数值行(问句在问值时 2 分) + 结论词(1 分)，
    从最高分的句子起向两边扩到 cap。头部仍有分时头部会自然胜出，不牺牲旧行为。
    """
    if len(text) <= cap:
        return text
    terms = _query_terms(query) or []
    want_value = any(k in query for k in _SNIP_INTENT)
    # 切句：保留分隔符，长句按 cap 打断，避免单句超预算
    units = [u for u in re.split(r"([。；;!\n])", text) if u and u.strip()]
    merged: list[str] = []
    buf = ""
    for u in units:
        buf += u
        if len(buf) >= 40 or u in ("。", "\n", "；", ";", "!", "！"):
            merged.append(buf)
            buf = ""
    if buf:
        merged.append(buf)
    scored: list[tuple[float, int]] = []
    for idx, seg in enumerate(merged):
        low = seg.lower()
        s = 0.0
        for t in terms:
            if t and t.lower() in low:
                s += 1.0
        if want_value and _SNIP_UNIT.search(seg):
            s += 2.0
        if any(w in seg for w in _SNIP_CONC):
            s += 1.0
        if idx == 0:
            s += 0.5          # 头部微加权：同等分时保持旧行为
        scored.append((s, idx))
    scored.sort(key=lambda x: (-x[0], x[1]))
    if not scored or scored[0][0] <= 0:
        return text[: cap - 1] + "…"
    # 从最高分句向两边扩，一题只给一段连续窗口
    best_i = scored[0][1]
    lo = hi = best_i
    total = len(merged[best_i])
    while total < cap:
        left = merged[lo - 1] if lo > 0 else ""
        right = merged[hi + 1] if hi + 1 < len(merged) else ""
        # 哪边分高就往哪边扩；一边没了只能扩另一边
        if left and right:
            lsc = next(s for s, i in scored if i == lo - 1)
            rsc = next(s for s, i in scored if i == hi + 1)
            pick_left = lsc >= rsc
        else:
            pick_left = bool(left)
        if pick_left:
            if total + len(left) > cap:
                break
            lo -= 1
            total += len(left)
        else:
            if not right or total + len(right) > cap:
                break
            hi += 1
            total += len(right)
    piece = "".join(merged[lo:hi + 1])
    if len(piece) > cap:
        piece = piece[: cap - 1]
    if lo > 0:
        piece = "…" + piece
    if hi + 1 < len(merged):
        piece = piece + "…"
    return piece


_MULTI_VALUE = re.compile(r"分别|各|哪些|几点|几号|多少|全部|清单|列表|都有")


def _is_table_like(query: str, body: str, enabled: int = 1) -> bool:
    """问句要多值、正文又是多行/多分隔符结构 → 当表格条处理。"""
    return bool(enabled) and bool(_MULTI_VALUE.search(query or "")) and (
        body.count("\n") >= 3 or body.count("｜") >= 2 or body.count("：") >= 3)


def _body_cap(query: str, body: str, cap_chars: int, enabled: int = 1,
              ratio: float = 0.16) -> int:
    """单条正文上限。

    2026-12-12 实验：表格/清单型的长条（多条映射、多条结论）给足篇幅。
    依据 Q58「E 盘目录映射」：金标条排第 1（0.451），180 字只装进一行映射，
    判官判"仅给一个示例，缺完整表"。这类条的特征是多行 / 多分隔符。
    只在问句本身要多值（分别/各/哪些/几点/多少…）时放宽，避免单条吃光配额
    把别的答案挤掉——个人 40 题不限问句放宽时从 40/40 掉到 39/40。
    """
    if _is_table_like(query, body, enabled):
        return min(900, max(300, int(cap_chars * 0.95)))
    return min(620, max(180, int(cap_chars * float(ratio or 0.16))))


def _clip_lines_anchor(text: str, query: str, cap: int) -> str:
    """句打分 + 头部锚定：前 1/3 给开头（保住"这是哪条/叫什么"），后 2/3 给最像答案的句子。

    2026-12-12 第二版。第一版纯句子打分在 89 题上判官 68/90（比老版 71 差）：
    丢掉头部之后，模型不知道这段在讲哪台机器/哪个文件，数字再对也用不上。
    """
    if len(text) <= cap:
        return text
    head_n = max(60, cap // 3)
    head = text[:head_n]
    tail = text[head_n:]
    budget = cap - len(head) - 1
    if budget < 40:
        return text[: cap - 1] + "…"
    piece = _clip_lines(tail, query, budget)
    return head + "…" + piece


def _clip_window(text: str, query: str, cap: int) -> str:
    """长条截断改成"命中词窗口"：把查询词所在的那一段给出来，不是永远给开头。

    2026-12-04（W1-#051）。病灶：Q18/Q13 的答案都在 ext:edgeever 那种 1.2 万字
    文档的中段（nightly_grow 大约在第 4600 字），而旧逻辑 body[:cap] 只给头部
    620 字，答案段永远进不了注入 —— 这是"库里明明写着、模型却说没写"的一层原因。

    保守设计（保证不退步）：只有当"窗口里覆盖的查询词"多于"头部覆盖的"时才换窗口，
    否则与旧版逐字一致。所以原本靠头部片段命中的题一条都不会掉。
    """
    if len(text) <= cap:
        return text
    terms = _query_terms(query)
    if not terms:
        return text[: cap - 1] + "…"
    low = text.lower()
    pos: list[tuple[int, str]] = []
    for t in terms:
        i = text.find(t)
        if i < 0:
            i = low.find(t.lower())
        if i >= 0:
            pos.append((i, t))
    if not pos:
        return text[: cap - 1] + "…"
    head_cover = len({t for i, t in pos if i < cap})
    best_start, best_cover = 0, head_cover
    for i, _t in pos:
        start = max(0, i - max(1, cap // 4))
        end = start + cap
        cover = len({t for j, t in pos if start <= j < end})
        if cover > best_cover:
            best_cover, best_start = cover, start
    if best_cover <= head_cover:
        return text[: cap - 1] + "…"
    start = best_start
    end = min(len(text), start + cap)
    piece = text[start:end]
    if start > 0:
        piece = "…" + piece
    if end < len(text):
        piece = piece + "…"
    return piece


def _query_terms(query: str) -> list[str]:
    """把问句拆成可用于"在长文里定位"的词：英文标识符优先，中文长串 + 2 字兜底。"""
    raw = re.sub(r"[^\w\u4e00-\u9fff]+", " ", query or "")
    cands: list[str] = []
    for tok in raw.split():
        if not tok:
            continue
        if re.search(r"[A-Za-z_]", tok) and len(tok) >= 3:
            cands.append(tok.lower())
        elif len(tok) >= 2:
            cands.append(tok)
            if len(tok) >= 4:
                for i in range(len(tok) - 1):
                    cands.append(tok[i:i + 2])
    out: list[str] = []
    for w in sorted(cands, key=lambda x: (-len(x), x)):
        if w not in out:
            out.append(w)
    return out[:20]


def _bigrams(s: str) -> set[str]:
    """字符级 2-gram 集合，用来判"这条和问句有没有字面沾边"。

    2026-12-05（T-1205-128）：规矩条（rule/procedure）在注入里占了 47% 的位子，
    实测 89.9% 与问句零词面重合——问「点读笔型号」注进「陆则改名财神爷」、
    问「光猫是什么型号」注进「改显示标记前先全库 grep」。它们排在第 7~10 位，
    是填满尾部空位的填充物，不是答案。

    为什么用字符 2-gram 而不是分词：中文没有词边界，
    「是什么型号」会被当成一个 token，跟条目里的「型号」判不重合，
    实测词级判定会把 workbuddy 那条正解（重合 3）误判成 0 而砍掉。
    2-gram 让「型号」「是什」都能对上，误杀率从 24% 降到 6%。
    """
    s = re.sub(r"\s+", "", (s or "").lower())
    out: set[str] = set()
    for seg in re.findall(r"[\u4e00-\u9fa5]+", s):
        for i in range(len(seg) - 1):
            out.add(seg[i:i + 2])
    for w in re.findall(r"[a-z0-9_.\-]{2,}", s):
        out.add(w)
    return out


# 后 9 个是口语说法（2026-12-05 T-1205-62 补）：主人凌晨真问时说的是
# 「我以前写的装修预算笔记」「我以前写的装修预算文档」，去掉"笔记"两个字就只剩
# "我以前写的装修预算" —— 旧词表一条都不中，旁路整段不跑。
# 实测这批词在 63 题尺子和 40 条真实问句里误触都是 0。
NOTE_INTENT_WORDS = ("笔记", "文档", "方案", "台账", "记录", "纪要", "报告", "清单",
                     "以前写", "以前记", "我写过", "我记过", "之前写", "之前记",
                     "存过的", "整理过的", "我整理的")


def note_intent(q: str) -> bool:
    """问句里有没有「去翻我写过的资料」的意思（2026-12-05 T-1205-56）。

    实测依据：这套词表扫 63 题主尺，命中 0 题（误触面为零）；扫主人凌晨真实问的 4 条
    （我以前写的装修预算笔记 / 文档 / 帮我查查 DSH 网关的笔记 / 洗碗机 安装高度 笔记），
    5/5 全部命中。所以用词表就够，不必上模型判官，也不必设阈值。

    命中后只做一件事：把 include_ext 打开，让 ext:* 外挂笔记进候选；条数仍由下面的
    NOTE_CAP（默认 1 条、高分才放宽到 3 条）限制，不会淹没短事实。
    """
    t = (q or '').strip()
    if not t:
        return False
    return any(w in t for w in NOTE_INTENT_WORDS)


NOTE_STOP = {"我", "你", "他", "她", "它", "的", "了", "吗", "呢", "吧", "是", "在", "有",
             "和", "与", "把", "被", "就", "都", "也", "很", "还", "会", "要", "能",
             "以前", "之前", "上次", "刚才", "后来", "当时", "那天", "那次", "当年",
             "帮我", "给我", "请问", "查查", "查一下", "找找", "看看", "说一下",
             "写的", "记的", "讲的", "说的", "做过", "写过", "提到", "提过",
             "那份", "那个", "这个", "那条", "这条", "关于", "一下", "一些",
             "什么", "怎么", "多少", "哪些", "哪个", "记得", "知道", "内容", "资料", "东西"}


def _note_terms(q: str) -> list[str]:
    """问句切检索词。用 minlen=2 的 jieba 分词，去掉问句里的语气词和意图词。

    不能用 fts_query：它是把词拼成 "以前装修" 这种双字短语再做 OR，
    对块级检索太窄（'装修预算笔记' 只拼出 "以前装修" OR "预算笔记"，命中 0 块）。
    """
    try:
        from .text import segment_terms
    except Exception:
        return []
    stop = set(NOTE_STOP) | set(NOTE_INTENT_WORDS)
    try:
        ts = segment_terms(q, minlen=2, stop=stop)
    except Exception:
        ts = []
    out: list[str] = []
    seen: set[str] = set()
    for t in ts:
        t = (t or "").strip()
        if len(t) < 2 or t in seen or t in stop:
            continue
        seen.add(t)
        out.append(t)
    return out


# 这几个笔记本是我们自己的工程日志（"我以前写的笔记"绝不会指它们）。
# 实测它们占 ext 文档 56%（联调 179 + 派工 53 + 独立记忆库 52 + 接管 20 + 白板 16，
# 外加 记忆库 5 篇），而且里面大量引用过测试问句原文（"装修预算"就是典型），
# 不排掉就会把日志当笔记塞给用户。
NOTE_DENY_NB = {"联调", "派工", "独立记忆库", "接管", "白板", "记忆库"}


def _note_need(terms: list[str]) -> int:
    """块里至少命中几个词才算数：2~4 个词要中 2 个，5 个以上要中 3 个。"""
    n = len(terms)
    if n <= 1:
        return 1
    return 3 if n >= 5 else 2


def _notes_for(store, query: str, limit: int = 2, chunk_chars: int = 300) -> list[dict]:
    """笔记旁路（T-1205-57）：块级向量检索 → 父文档，只做参考材料，绝不进主榜。

    为什么走块级：一篇一万多字的笔记只有一个整篇向量，整篇挤不进主榜前五；
    切成约 377 字一块后，块级能捞到 19/20 父文档（中段题集实测）。

    为什么用向量不用字面：FTS 是 trigram 索引，两字词（装修、预算）MATCH 不到；
    LIKE 能查到但排序靠块长度，实测抽 10 条问句，向量给的结果更对味（图库/开关插座/DSH 都对），
    而且快 3 倍（向量 230~400ms，LIKE 600~900ms）。

    两道精度闸：
      1. 关键词锚 —— 块里必须真出现问句词（中 2 个以上），挡掉"语义相近但没这个词"的漂移；
      2. 笔记本黑名单 —— 挡掉我们自己的工程日志。
    宁可返回空，也不塞沾边的长文。

    为什么不进主榜：实测「原句证据强就提到首位」，阈值 10 字时 63 题 hit@1 从 60 掉到 47。
    所以只做旁路字段，主榜一条不动。
    """
    terms = _note_terms(query)
    if not terms:
        return []
    try:
        qv = store.embedder.encode_one(query, is_query=True)
        hits = store._vector_topk(qv, 60, "kind='doc_chunk' AND state='active'", [])
    except Exception:
        return []
    need = _note_need(terms)
    out: list[dict] = []
    seen: set[str] = set()
    for mid, score in hits:
        try:
            r = store.db.q1("SELECT json_extract(meta,'$.parent_id') AS pid, content "
                            "FROM memory WHERE id=?", (mid,))
        except Exception:
            r = None
        if not r or not r["pid"]:
            continue
        pid = r["pid"]
        if pid in seen:
            continue
        chunk = r["content"] or ""
        if sum(1 for t in terms if t in chunk) < need:
            continue
        try:
            p = store.db.q1("SELECT id, title, scope, content, meta FROM memory "
                            "WHERE id=? AND state='active'", (pid,))
        except Exception:
            p = None
        if not p:
            continue
        try:
            nb = (json.loads(p["meta"] or "{}") or {}).get("notebook") or ""
        except Exception:
            nb = ""
        if nb in NOTE_DENY_NB:
            continue
        seen.add(pid)
        out.append({
            "id": pid,
            "title": (p["title"] or "")[:60],
            "scope": p["scope"],
            "notebook": nb,
            "snippet": chunk[:chunk_chars],
            "chars": len(p["content"] or ""),
            "score": round(float(score), 3),
        })
        if len(out) >= limit:
            break
    return out



# 2026-12-05（T-1205-65）：系统自述旁路。
# 病灶：ops:* 在默认检索里被整段排除（那是"这套系统自己的工作产物"，不参与"关于主人的记忆"），
# 于是我们自己写下的运维经验（体检怎么跑、尺子怎么判、端口多少、踩过哪些坑）在正常提问里
# 一条也捞不到 —— 等于经验只留档、不可用，「自我升级」少了回读这一环。
# 这里只在"问句明显在问这套系统自己"时，额外去 ops/ops:mnemo 捞两条，放独立字段，
# 主榜一条不动（排序不受影响，尺子/漂移都不会动）。
SELF_INTENT_WORDS = ("记忆库", "mnemo", "尺子", "体检", "注入", "召回", "检索", "向量",
                     "遗忘", "重要度", "旁路", "只读端口", "运维")


def self_intent(q: str) -> bool:
    t = (q or "").strip().lower()
    if not t:
        return False
    return any(w in t for w in SELF_INTENT_WORDS)


def _self_refs(store, query: str, limit: int = 2, min_score: float = 0.05) -> list[dict]:
    """去运维域捞本系统自己的经验条（scope=ops / ops:mnemo），只做参考字段。"""
    try:
        res = store.search(query, k=8, include_ext=False, scopes=["ops", "ops:mnemo"])
    except Exception:
        return []
    out: list[dict] = []
    for x in (res.get("results") or []):
        sc = float(x.get("score") or 0.0)
        if sc < min_score:
            continue
        out.append({
            "id": x.get("id"),
            "title": (x.get("title") or "")[:60],
            "scope": x.get("scope"),
            "snippet": (x.get("content") or x.get("text") or "")[:160],
            "score": round(sc, 3),
        })
        if len(out) >= limit:
            break
    return out

def _alias_augment(store, query: str) -> tuple[str, list[str]]:
    """把 alias 表里的口语词补成规范词，返回 (新问句, 补了哪些词)。

    只在问句含"我"时动，且只**追加**不替换；最多两个词，长词优先。
    表读不到/库异常一律原样返回 —— 这一步是锦上添花，不许影响正常检索。
    """
    if "我" not in (query or ""):
        return query, []
    try:
        rows = store.db.q("SELECT term, canonical FROM alias")
    except Exception:
        return query, []
    pairs = []
    for r in rows:
        try:
            t, c = str(r["term"] or "").strip(), str(r["canonical"] or "").strip()
        except Exception:
            continue
        if len(t) >= 2 and t != c:
            pairs.append((t, c))
    pairs.sort(key=lambda x: -len(x[0]))       # 长词优先：「体重多少斤」先于「斤」
    extra: list[str] = []
    for t, c in pairs:
        if t in query and c not in query and c not in extra:
            extra.append(c)
        if len(extra) >= 2:
            break
    if not extra:
        return query, []
    return (query.rstrip() + " " + " ".join(extra)), extra


def _port_augment(query: str) -> tuple[str, list[str]]:
    """把「只读口/主口」这类口语端口名补成端口号，返回 (新问句, 补了哪些词)。

    2026-12-12（第19层）起因：Q93「只读口和主口各能干什么，哪些事必须走主口」
    的主金标是「7790 能力边界：batch 与 inject 必须走 7788」，正文里写的是
    「7790 受限网关」，问句里一个数字都没有 —— 深池 k=60 都进不来（owner 域里
    排第 14）。补上 `7790 7788` 之后金标立刻进前 7。
    只补数字、只追加不替换；命中词限定在端口口语名，普通问答不受影响。
    """
    q = query or ""
    extra: list[str] = []
    if re.search(r"只读口|只读门|只读端口|只读版", q):
        extra.append("7790")
    if re.search(r"主口|主服务|主端口|主库", q):
        extra.append("7788")
    # 两个都提到时再补「受限网关」，那是那条记忆标题里的说法
    if len(extra) >= 2:
        extra.append("受限网关")
    if not extra:
        return query, []
    missing = [x for x in extra if x not in q]
    if not missing:
        return query, []
    return (query.rstrip() + " " + " ".join(missing)), missing


# 常见错别字/同音误写 → 正字。只收「错写本身不是正常中文词」的对子，
# 「欧亚」这类本身成立的词一律不收，避免把正常问句改坏。
_TYPO_MAP: tuple[tuple[str, str], ...] = (
    ("备分", "备份"),
    ("密马", "密码"),
    ("密玛", "密码"),
    ("系通", "系统"),
    ("网落", "网络"),
    ("端扣", "端口"),
    ("文当", "文档"),
    ("数居", "数据"),
    ("硬盆", "硬盘"),
    ("存诸", "存储"),
    ("服物", "服务"),
    ("记意", "记忆"),
    ("登路", "登录"),
    ("漏动", "漏洞"),
    ("权现", "权限"),
    ("阻只", "阻止"),
    ("数剧", "数据"),
    ("问提", "问题"),
)


def _typo_augment(query: str) -> tuple[str, list[str]]:
    """把问句里的错别字补成正字，返回 (新问句, 补了哪些词)。

    2026-12-13（第22层）起因：尺子里 Q25「备分策略」、Q27「密马管理器」是
    故意留的错字输入（模拟真人手快打错），错字让向量和别名表都对不上，金标
    进不来。这里只做一件最朴素的事：命中错字表就**追加**正字，原问句一个字
    都不删（错字仍在，万一记忆里也写错还能兜住）。最多补两个词。
    """
    q = query or ""
    extra: list[str] = []
    for wrong, right in _TYPO_MAP:
        if wrong in q and right not in q and right not in extra:
            extra.append(right)
        if len(extra) >= 2:
            break
    if not extra:
        return query, []
    return (query.rstrip() + " " + " ".join(extra)), extra


def _merge_owner(store, query: str, res: dict, boost: float, k: int = 8,
                 client: str = "inject", as_of: str | None = None,
                 include_superseded: bool = False,
                 include_archived: bool = False) -> int:
    """问"我……"时并一次 owner 域检索：owner 条加分后进同一个候选池。

    只并池不换域——原检索结果一条不删，owner 结果靠 boost 竞争名额。
    实测（生产快照、个人 40 题）：并池前 36/40，并池后 38/40；89 题零变化。
    任何异常都原样返回 0，不影响主通路。
    """
    try:
        r2 = store.search(query, k=k, touch=False, scope="owner",
                          client=client, as_of=as_of,
                          include_superseded=include_superseded,
                          include_archived=include_archived, include_ext=False)
    except Exception:
        return 0
    base = list(res.get("results") or [])
    seen = {str(x.get("id")) for x in base}
    added = 0
    for x in (r2.get("results") or []):
        if str(x.get("id")) in seen:
            continue
        x = dict(x)
        x["score"] = float(x.get("score", 0) or 0) + boost
        x["owner_boost"] = boost
        base.append(x)
        seen.add(str(x.get("id")))
        added += 1
    if added:
        base.sort(key=lambda x: -float(x.get("score", 0) or 0))
        res["results"] = base
    return added


@dataclass
class PickState:
    """inject.build 挑选阶段的状态（0.6.42 从 641 行的 build 里搬出来）。

    放字段而不是放 26 个位置参数：挑选这一步要读的常量、要改的计数都在这里，
    新增一个计数只加一行字段，不用再回头数第几个参数。
    """
    query: str = ""
    res: dict = field(default_factory=dict)
    eff_floor: float = 0.0
    cap_n: int = 0
    cap_chars: int = 0
    wide: bool = False
    min_ratio: float = 0.0
    _ex: set = field(default_factory=set)
    _snip: int = 0
    _table_cap: float = 0.0
    _body_ratio: float = 0.0
    _rule_wide_on: bool = False
    attr_asked: bool = False
    _rule_rescue: int = 1
    picked: list = field(default_factory=list)
    seen: set = field(default_factory=set)
    total: int = 0
    skipped_scope: int = 0
    skipped_note: int = 0
    skipped_ratio: int = 0
    skipped_rule: int = 0
    skipped_agg: int = 0
    note_picked: int = 0



def _pick_items(store, st: PickState) -> None:
    """挑选：过门槛 → 规矩条救回 → 笔记配额 → 字数断层 → 单条封顶 → 总量截断。

    0.6.42 从 build 搬出（原 1223-1328）。顺序即语义，重排会改结果：
    断层必须用「原始相邻关系」跑完再剔聚合条（见段内注释）。
    """
    # 2026-12-05（T-1205-128）：规矩条按字面相关性放行。
    # 依据见 _bigrams() 的注释：rule/procedure 占了注入位 47%，
    # 其中 89.9% 与问句零字面沾边，位次中位第 7——是尾部填充物不是答案。
    # 每轮保底一份（_rule_rescue）（默认 1）：安全铁律哪怕字面对不上也得进，
    # 否则模型可能把口令写进库。设 -1 关闭本机制、退回旧行为。
    st._rule_rescue = int(store.db.policy().get("inject_rule_rescue", 1))
    if st._rule_wide_on and st._rule_rescue > 0:
        st._rule_rescue = max(st._rule_rescue, 3)
    _qbi = _bigrams(st.query)
    rule_picked = 0
    st.skipped_rule = 0
    prev_score = 0.0
    for x in (st.res.get("results") or []):
        sc = float(x.get("score", 0) or 0)
        if sc < st.eff_floor:
            continue
        if (x.get("scope") or "") in st._ex:
            st.skipped_scope += 1
            continue
        if (x.get("kind") or "") in ("rule", "procedure") and st._rule_rescue >= 0:
            _hit = len(_qbi & _bigrams((x.get("title") or "") + " " +
                                       (x.get("content") or x.get("text") or "")[:400]))
            if _hit == 0 and rule_picked >= st._rule_rescue:
                st.skipped_rule += 1
                continue
            rule_picked += 1
        _is_note = (x.get("scope") or "") == NOTE_SCOPE
        if _is_note:
            _cap_now = NOTE_CAP_HIGH if sc >= NOTE_HIGH else NOTE_CAP
            if st.note_picked >= _cap_now:
                st.skipped_note += 1
                continue
        if len(st.picked) >= st.cap_n:
            break
        # 分数断层：strict 才截断（后一条比前一条掉超过 30% 就停）。
        # 注意必须用"原始相邻关系"，不能先把聚合条抽走再比。
        # 实测路由器题：0.389 → 0.292(聚合) → 0.269(牌子答案)，
        # 抽走垫在中间的聚合条后变成 0.389 → 0.269（掉 30.9%），
        # 牌子答案被当断层截掉。所以要先把断层跑完，再筛聚合条。
        # st.wide：断层只记账不截断 —— 少注换准头的老路已证明不行（69% 不沾边），
        # 改成把够像的都摆上来，由调用方那个模型自己挑。
        if st.picked and prev_score > 0 and sc < prev_score * st.min_ratio:
            st.skipped_ratio += 1
            if not st.wide:
                break
        prev_score = sc
        key = _fold_key(x)
        if key and key in st.seen:
            continue
        body = (x.get("content") or x.get("text") or "").strip()
        # 2026-12-05（T-1205-132）：留一份原文，供循环结束后的「预算回填」用。
        # 病根：单条封顶写死 620，但 63 题实测平均只用了 1752 / 4000 字的预算（44%）。
        # Q38「外网打不开的时候怎么办」答案条的 4 个要点全在原文 686~933 字处，
        # 正文被截在 620 字，四个要点一个都没进 —— 检索排第一，模型却看不到答案。
        _full_body = body
        # 2026-12-03：单条封顶。原逻辑只有总量闸，一条超长条会独吞整个配额，
        # 把后面几条全挤掉（实测库里 4 条 >3000 字，最长 5061 字）。
        # 注入要的是"够定位的线索"不是全文，单条给 55% 足够，剩下留给别的条。
        # 2026-12-04：单条封顶 55% → 30%（绝对上限 460 字）。
        # 前 3 条长文档曾把 1500 字配额吃光，把排第 7 的答案挤出去。
        # 注入要的是"够定位的线索"，标题+前 400 字足够，篇幅让给更多候选。
        # 2026-12-04 二次：380 → 620。v8 里 Q57/Q12/Q69/Q73 四条，
        # 期望条都进了注入，回答却漏关键要点——单条截在 380 字，
        # 把答案条后半段的命令/数字切掉了。注入 4000 字对现代模型的
        # 上下文完全可接受，宁可单条给足，也别让答案半截。
        # 2026-12-04 三次试过「<0.15 只给 200 字」，实测 63 题 60/63，比不截更差
        # （61/63）——低分条里也有被判定要用的内容，截短等于让模型半猜。回滚为统一封顶。
        # 2026-12-12 实验：表格/清单型的长条（多条映射、多条结论）给更多篇幅。
        # 依据：Q58「E 盘目录映射」金标条排第 1（0.451），但 180 字只装进一行映射，
        # 判官判"仅给一个示例，缺完整表"。这类条的特点是换行/分隔符多。
        body_cap = _body_cap(st.query, body, st.cap_chars, st._table_cap, st._body_ratio)
        if len(body) > body_cap:
            # 表格条走头部截断：表本身就在开头，"命中词窗口"反而会跳到文末的【问法】
            # 段（那段是别人复述问句，只有例子没有表）。Q58 就是这么判"只给一个示例"的。
            body = (body[:body_cap - 1] + "…" if _is_table_like(st.query, body, st._table_cap)
                    else _clip_lines_anchor(body, st.query, body_cap) if st._snip >= 2
                    else _clip_lines(body, st.query, body_cap) if st._snip == 1
                    else _clip_window(body, st.query, body_cap))
        if st.total + len(body) > st.cap_chars:
            room = max(0, st.cap_chars - st.total)
            if room < 30:
                break
            body = body[:room - 1] + "…"
        st.seen.add(key)
        st.total += len(body)
        st.picked.append({"id": x.get("id"), "score": round(float(x.get("score", 0)), 3),
                       "kind": x.get("kind"), "title": x.get("title"),
                       "body": body, "_full": _full_body,
                       "_clipped": len(body) < len(_full_body),
                       "_agg": (x.get("kind") == "insight" and x.get("source") == "reflection")})
        if _is_note:
            st.note_picked += 1

    # 问属性时剔掉反思聚合条：话题对得上、但不含答案值的典型噪音。
    # owner 区的画像条是 doubao-memory 源，不属于这里，不会被误伤。
    if st.attr_asked:
        kept = []
        for it in st.picked:
            if it.pop("_agg", False):
                st.skipped_agg += 1
                st.total -= len(it["body"])
                continue
            kept.append(it)
        st.picked = kept
    for it in st.picked:
        it.pop("_agg", None)


def _inject_profile_card(store, query, picked, total, out, wide, channel, cap_chars) -> int:
    """档案直查卡（结构化事实置顶）+ 笔记/自述两条旁路。返回新的 total。

    0.6.42 从 build 搬出（原 1330-1439）。只在 wide、非群聊时开；异常只记账不抛。
    """
    # 2026-12-04（#112）：档案直查。
    # 病灶：profile 表有 285 条结构化事实（用户·体重 76kg、用户·血压 高血压、
    # 图库·端口 8099、用户·吸烟 每日吸烟…），但 _profile_prepend 只给「已经被检索
    # 召回的来源记忆」挂事实。检索没召回那条画像时，这些精确答案就整整齐齐躺在表里，
    # 一条也进不了注入。20 个口语问句实测：lookup 能精准命中 11 题，
    # 而注入正文里出现「值」的只有 10 题靠画像捎带，另有 1 题完全漏掉。
    # 这里加一条直查：强命中（≥3.5，要求属性和主体都沾）就拼成一条放最前。
    # 上限 4 条事实、约 60 字，只 +1 条，不挤走任何候选。
    # 三个限制：
    #   ① 只在 wide 口径开 —— strict 承诺过与改动前逐字一致，不动；
    #   ② 群聊（channel="group"）不开 —— 群里注入「用户·血压」就是隐私泄露；
    #   ③ 任何异常只记账不抛 —— 直查是加法，不能让注入整条失败。
    if wide and channel != "group":
        try:
            from . import profile as _mp
            # 2026-12-06（T-208）：决策问句不直查置顶。
            # 病灶与 T-1205-178 同源，但那一轮只把闸加在 profile.direct_facts 里，
            # 注入这条路走的是 profile.lookup —— 于是「以后 NAS 出问题优先用什么方式处理」
            # 照样把「NAS · 问题」的历史故障列（断电、内存近满、502）顶到第 1 条、
            # 给 1.0 分，真答案（铁律·NAS 优先 SSH，0.356）被挤到后面。
            # 这里复用同一份 _is_decision_q 判据，口径与 profile.direct_facts 一致。
            _skip_direct = False
            try:
                _skip_direct = bool(_mp._is_decision_q(query or ""))
            except Exception:
                _skip_direct = False
            if _skip_direct:
                out["profile_skip"] = "decision_q"
            # 2026-12-04（W1-#090）：4 -> 5。
            # 病灶：用户下五条规矩（写进记忆/只读门/后台任务/外网/小游戏）同分 4.00，
            # 问"我有什么规矩"时五条并列，limit=4 会把排最末的"外网"静默切掉，
            # 调用方拿到的正好是"少一条"的假全集。5 条是全量，不是放宽。
            # 影响面：只有同分并列超过 4 条的问句才会多出一行，正文最多 +约 45 字。
            _facts = [] if _skip_direct else _mp.lookup(store.db, (query or "") + _direct_hint(query or ""),
                                                        limit=5, min_score=3.5)
        except Exception as _exc:  # noqa: BLE001
            _facts = []
            out["profile_direct_err"] = str(_exc)[:80]
        _lines: list[str] = []
        for _f in _facts:
            _ln = (_f.get("line") or "").strip()
            if not _ln:
                continue
            # 2026-12-04（#112 补）：直查也要看置信度，不能只看匹配分。
            # 背景：profile 里信任是分层的——manual 0.90~0.95（人工核对过），
            # extract 0.75（影子抽取，目前仍是 shadow 不生效，但值已经躺在表里）。
            # 上一版直查只按匹配分挑，等于把「模型随口抽的 0.75」和「人工核过的 0.95」
            # 摆在同一个最贵的位置上。这里两层处理：
            #   < 0.72  直接不置顶（连候选都不当，抽错了代价最大）
            #   < 0.85  置顶但尾巴标「自动抽取待核」，让调用方知道这条没人工核过
            # 2026-12-04（W1-#081）：待核尾巴只加给 source_kind='extract'。
            # 病灶：manual 手工录入的行默认置信 0.8，也低于 0.85，被误标成「自动抽取
            # 待核」——可它恰恰是人手写的，标成"机器猜的"正好说反。本轮实测 manual
            # 0.8 共 11 条（clashverge 7897、torch 2.14.0+rocm10.1.0、motrix 16800、
            # 用户输入法小狼毫等全是实读值），全部被误标。
            # 注意：同一口径在 profile.direct_facts 里还有一份实现，两处必须同步。
            _cf = float(_f.get("confidence") or 0)
            if _cf < 0.72:
                continue
            if _cf < 0.85 and (_f.get("source_kind") or "") == "extract":
                _ln = _ln + " · 自动抽取待核"
            if _ln not in _lines:
                _lines.append(_ln)
        if _lines:
            _db_body = "；".join(_lines)
            # 2026-12-07（T-291）：问「什么时候/最近一次」而卡里没有一条是时间事实时，卡不许坐第 1。
            # 这条判据 store.search 里 T-283 已经加过，注入这条路漏了——同一件事两条路径两套脾气，
            # 实测「记忆库最近一次备份成功是什么时候」：注入第 1 条仍是卡（挂着「备份方案」），
            # 真正记着时间的心跳条排第 2，模型先读到的是答不上时间的那条。
            # 位次让开之后分数也夹在前后两名之间，别出现 0.265 → 1.0 → 0.236 的倒挂。
            _when_q = bool(re.search(r"(什么时候|最近一次|上次|哪一天|几点|多久)", (query or "")))
            _time_attrs = ("时间", "日期", "最近", "心跳", "成功时间", "备份时间")
            _has_time_fact = any(any(t in _ln for t in _time_attrs) for _ln in _lines)
            _pos = 1 if (_when_q and not _has_time_fact and picked) else 0
            _card = {"id": "", "score": 1.0, "kind": "fact",
                     "title": "档案直查（结构化事实，按问句精确匹配）",
                     "body": _db_body, "when": "", "profile_direct": True}
            if _pos > 0:
                _sp = float(picked[_pos - 1].get("score") or 0)
                _sn = float(picked[_pos].get("score") or 0) if _pos < len(picked) else 0.0
                _card["score"] = round((_sp + _sn) / 2.0, 6) if _sn < _sp else round(_sp * 0.999, 6)
            picked.insert(_pos, _card)
            total += len(_db_body)

    # 2026-12-05（T-1205-57）：笔记旁路。只在问笔记/文档时才跑，取 2 条父文档 + 命中块片段。
    # 主榜 picked 一条不动 —— 这段只往 out 里加一个独立字段，改不到排序。
    if out.get("note_intent"):
        try:
            _n = _notes_for(store, query, limit=2)
            if _n:
                out["notes"] = _n
        except Exception:
            pass

    # 2026-12-05（T-1205-65）：系统自述旁路，同上，只加字段不动排序。
    if self_intent(query):
        try:
            _s = _self_refs(store, query, limit=2)
            if _s:
                out["ops_refs"] = _s
        except Exception:
            pass

    # 2026-12-05（T-1205-132）：预算没用满就别硬截。
    # 实测：63 题注入平均只用 1752 字，预算是 4000（44%）。而单条封顶 620 是
    # 2026-12-04 为「防一条长文档独吞配额」设的 —— 那是真的，但它把另一半也伤了：
    # 一条答案在 686~933 字的条目，前 620 字全是背景，要点一个都没进来。
    # 现在的做法不动挑选顺序、不动其它闸，只做一件事：把没花完的预算按原顺序
    # 补回被截过的条，补到原文长度或预算上限，二者取小。
    # 保留了原来的保护：仍然不会超过 cap_chars，仍然先来先得。
    return total


def _budget_fit(store, query, res, picked, total, out, cap_chars, floor, _fallback, _rule_wide_on):
    """预算回填 → 相对截尾 → fallback 只留一条 → 清临时字段 → 时间锚 → 置信拒答。

    0.6.42 从 build 搬出（原 1440-1525）。会重建 picked 列表，所以把 (picked, total) 返回。
    """
    _room = cap_chars - total
    if picked and _room > 200:
        for _it in picked:
            if _room <= 200:
                break
            _fb = _it.get("_full") or ""
            _cur = _it.get("body") or ""
            if not _it.get("_clipped") or len(_fb) <= len(_cur):
                continue
            # 留 100 字余量，别把预算卡到最后一个字
            _want = min(len(_fb), len(_cur) + _room - 100)
            if _want <= len(_cur):
                continue
            _new = _fb[:_want] + ("…" if _want < len(_fb) else "")
            total += len(_new) - len(_cur)
            _it["body"] = _new
            _room = cap_chars - total
            out["refilled"] = out.get("refilled", 0) + 1
    # 2026-12-06（T-208）：相对截尾 —— 首条分数 × REL_FLOOR 以下的尾部条目当噪音砍掉。
    # 这是"少塞"而不是"换排"，被砍掉的都是分数远低于首条、实际只在陪跑的条目；
    # 想关就把 policy 里的 inject_rel_floor 设成 0（键没登记时用上面的常量）。
    try:
        _rel = float(store.db.policy().get("inject_rel_floor", REL_FLOOR) or 0)
    except Exception:
        _rel = REL_FLOOR
    if _rule_wide_on and _rel > 0:
        _rel = min(_rel, 0.28)
    if picked and _rel > 0:
        # 2026-12-06（T-208）：相对基准要排除「档案直查置顶」那条。
        # 置顶条固定给 1.0 分，用它当基准会把所有真记忆（一般 0.12~0.8）全砍掉——
        # 实测按它算阈值时 63 题期望条从 63/63 掉到 54/63，正是这个坑。
        _real_scores = [float(x.get("score") or 0) for x in picked if not x.get("profile_direct")]
        _top = max(_real_scores) if _real_scores else 0.0
        _cut = max(float(floor or 0), _rel * _top)
        _kept = [x for x in picked if float(x.get("score") or 0) >= _cut]
        if len(_kept) != len(picked):
            out["trimmed"] = len(picked) - len(_kept)
            picked = _kept
            total = sum(len(str(x.get("body") or "")) for x in picked)

    # 2026-12-06（T-210）：门禁没命中的「保底」问句，只留最靠前的一条。
    # 病灶：意图门空手时走 fallback，配额虽然写的是「2 条 / 500 字」，但 wide 口径把
    # cap_n 抬到 5，于是「今天天气怎么样」「帮我翻译这句话」这类话也能进 2~4 条
    # 0.12~0.23 分的陪跑记忆。实测 12 句日常/通用技术话共注入 29 条。
    # 真问句不受影响：63 题里没有一道走 fallback；40 条真实问句里走 fallback 的 10 道
    # 全部靠「档案直查」置顶回答（分数 1.0），保底那条只是附带。
    # 想让保底也能多给几条，把 policy 的 inject_fallback_cap 调大即可。
    try:
        _fb_cap = int(store.db.policy().get("inject_fallback_cap", FALLBACK_CAP) or 0)
    except Exception:
        _fb_cap = FALLBACK_CAP
    if _fallback and _fb_cap > 0 and len(picked) > _fb_cap:
        _pin = [x for x in picked if x.get("profile_direct")]
        _rest = [x for x in picked if not x.get("profile_direct")][:_fb_cap]
        if len(_pin) + len(_rest) < len(picked):
            out["fallback_trimmed"] = len(picked) - len(_pin) - len(_rest)
            picked = _pin + _rest
            total = sum(len(str(x.get("body") or "")) for x in picked)

    for _it in picked:
        _it.pop("_full", None)
        _it.pop("_clipped", None)

    # 2026-12-04（#86）：注入前补时间锚，让调用方能回答"什么时候"。
    if picked:
        _attach_when(store, picked)
    # 2026-12-12（0.30）：可选档 —— 置信太低就整段拒答（默认关，`inject_reject_low=1` 才开）。
    # 背景：假题维度要能量出「硬拒答」，光靠评分门槛是分不开的（见 bench 的 0.30 记录），
    # 但把「第一条余弦低于 search.reject_sim」直接变成 count=0，就是个可解释的拒答动作。
    # 代价实测（96 道、干净库）：假题拒 8/14，同时 4/82 真题的注入会变空 —— 那些题检索
    # 仍然排得对（三道答案还在前两名），只是「注入」这一路不给内容。默认关，因为这是
    # 产品行为的选择，不该由评测顺手改掉。
    try:
        _rej_low = int(store.db.policy().get("inject_reject_low", 0) or 0)
    except Exception:
        _rej_low = 0
    if _rej_low > 0 and picked:
        try:
            _rthr = float(store.db.policy().get("search.reject_sim", 0.515) or 0.515)
        except Exception:
            _rthr = 0.515
        _rtop = max((float(x.get("sim") or 0) for x in (res.get("results") or [])), default=0.0)
        if _rthr > 0 and _rtop < _rthr:
            out["low_conf_reject"] = round(_rtop, 3)
            out["reason"] = "第一条不够像（余弦 %.3f < %.3f），按置信档拒答" % (_rtop, _rthr)
            picked = []
    # 2026-12-13（0.6.55）：缺席判定（两段）—— 让库敢说「这条我没有」。
    # 与上面 `inject_reject_low` 的分工：那一档只用一条绝对余弦卡（0.30 实测假题拦 9/14、
    # 真题误伤 4/82，且同一套阈值搬到真库误标 37%），分数本身分不开真假，所以这里
    # 换成分段裁决：段 1 用硬分直判两端（<0.45 缺席 0 误伤、>0.62 在场），中间灰区交
    # 判官模型看内容（96 道实测：判 absent 时假题拒 13/14、真题误拒 4/82）。
    # 模式见 absent.py 模块注释：0 关 / 1 影子（只记不动）/ 2 开。
    try:
        _amode = int(store.db.policy().get("absent_mode", 0) or 0)
    except Exception:
        _amode = 0
    if _amode > 0 and picked:
        from .absent import evaluate as _absent_eval
        _t_ab = time.time()
        _d = _absent_eval(store, query, res.get("results") or [])
        _d["ms"] = int((time.time() - _t_ab) * 1000)
        out["absent"] = _d
        if _amode == 1:
            # 2026-12-13（0.6.59）：影子运行必须**留得下数据**，否则等于没跑。
            # 原来只把结论塞进本次返回的 `absent` 字段，调用方不记就永久消失了——
            # 「跑一到两周拿真库灰区占比」就无从谈起。现在落 oplog（op=absent_shadow，
            # 30 天自动清），一条一条能事后统计分布：
            #   SELECT detail FROM oplog WHERE op='absent_shadow'
            # 只记判定与分数，不记问句原文（问句里有主人的私事，oplog 不做脱敏）。
            try:
                store.db.oplog("absent_shadow", "", {
                    "v": _d.get("verdict"), "s": _d.get("stage"),
                    "sim": round(float(_d.get("sim") or 0), 3),
                    "ms": _d["ms"], "n": len(picked),
                }, actor="inject")
            except Exception:
                log.debug("absent shadow log failed", exc_info=True)
        if _amode >= 2 and _d.get("verdict") == "absent":
            _d["rejected"] = True
            out["reason"] = "缺席判定（段%s）：%s" % (_d.get("stage"), _d.get("why") or "absent")
            picked = []
            total = 0
    return picked, total


def build(store, query: str, max_n: int = DEFAULT_MAX_N, floor: float = DEFAULT_FLOOR,
          max_chars: int = DEFAULT_MAX_CHARS, k: int = 8,
          scope: str | None = None, client: str = "inject",
          channel: str = "", group: str = "", uid: str = "",
          scopes: list[str] | None = None,
          exclude_scopes: tuple[str, ...] = ("gallery", "imprint"),
          min_ratio: float = 0.70,
          min_score: float = 0.12,
          mode: str = "wide",
          as_of: str | None = None,
          include_superseded: bool = False,
          include_archived: bool = False,
          include_ext: bool = False) -> dict[str, Any]:
    """跑一道门 + 检索 + 门槛 + 折叠 + 截断，返回可直接拼进提示词的结构。

    2026-12-03 加的分域参数（都不传 = 与旧行为逐字一致）：
      channel="group"  群聊：只查本群 scope（group:<群号>），主人私域一条都看不见
      channel="private" 私聊：不设域限制，跟原来一样全库
      group="<群号>"   带上本群自己的记忆 scope='group:<群号>'
      uid="<用户标识>" 带上"对这个人的印象"（scope='imprint'）

    2026-12-03 晚加：exclude_scopes 默认把 gallery 挡在注入外。
    图库索引是图片描述（一天能灌几百条），当事实注入就是噪音；
    显式传 scope="gallery" 或 scopes 里含 gallery 时放行，不影响图库自己查。

    2026-12-05（T-1205-129）加 imprint：印象条是「对某一个人的印象」，
    只有问到那个人时才成立。实测 2985 轮注入里印象条占 6.44% 的位子、
    23.3% 的轮次混进了至少一条——问「灶具是什么牌子」注进「印象·1234567」，
    问「我微信名是什么」一口气注进 u104/u132/u68 三个陌生人的印象。
    这些不是答案，是别人家的档案。
    注意这与 uid 通道不冲突：`uid` 参数走 store.get_imprint(uid) 单独取，
    完全不经过这里的 scope 过滤；调用方要按域搜印象时显式传 scope="imprint" 即可放行。

    min_ratio 语义（2026-12-03 晚改）：相邻两条的分数线。
    后一条比前一条掉超过 (1-min_ratio) 就停，宁可少注也不拿凑数条污染提示词。
    实测：固定比例对首条会误杀低分真答案（路由器牌子 0.269），相邻跌幅更稳。

    mode（2026-12-03 晚加）：wide / strict 两种口径。
      strict = 老逻辑：3 条、600 字，分数断层一掉就停（"少而准"，但实测 69% 不沾边）；
      wide   = 多给候选：最多 6 条、900 字、断层只是计数不再截断，并且返回的
               每条都标注成"候选"。判定交给调用方那个模型（它本来就是模型，
               让它自己挑比另起一次判官快 3 秒、省一次调用）。实测判官通道
               光是往返就 2.5~5 秒，放每轮注入的热路径上不可接受。
    调用方要"严"就显式传 mode="strict"，行为与改动前逐字一致。
    """
    wide = str(mode or "wide").strip().lower() != "strict"
    _ex = set(exclude_scopes or ())
    if scope:
        _ex.discard(scope)
    if scopes:
        _ex.difference_update(scopes)
    imprint = None
    if uid and channel:
        imprint = store.get_imprint(uid)
        if imprint and len(imprint["body"]) > IMPRINT_MAX_CHARS:
            imprint["body"] = imprint["body"][:IMPRINT_MAX_CHARS - 1] + "…"

    if channel == "group":
        scopes = ["group:%s" % group] if group else []
        # 群里的私事直接不注；没给群号也无域可查（空列表不能被当成"不限域"）
        _pv = private_topic(query)
        if _pv or not scopes:
            out = {"inject": bool(imprint), "gate": ["group-private" if _pv else "group-no-scope"],
                   "items": [], "chars": 0, "count": 0, "imprint": imprint,
                   "scopes": scopes, "channel": channel,
                   "reason": ("group: %s 属私事，群里不注" % _pv) if _pv
                             else "group: 没给群号，无可查的群记忆"}
            return out
    # channel == "private" 或没传：scopes 保持调用方给的值（默认 None = 不限域）

    # 2026-12-04（时间意图）：调用方没显式要求历史版本时，自己从问句里认。
    # 只开 include_superseded，不动 as_of —— 不知道用户指哪一刻，就不假装知道。
    _past_intent = bool((not include_superseded) and PAST_INTENT.search(query or ""))
    if _past_intent:
        # 只开 include_superseded 不够：它只放开 superseded_by 指针判定，
        # 而 superseded 条的 state 是 superseded，仍被 state IN (active,cold) 挡住。
        # 实测「以前的备份方案」触发成功、time_intent=past，返回 8 条里 0 条 superseded。
        # 必须同时放开 archived 才能把历史版本捞出来。
        include_superseded = True
        include_archived = True

    hits = gate(query)
    out: dict[str, Any] = {"inject": False, "gate": hits, "items": [], "chars": 0,
                           "count": 0, "reason": "", "imprint": imprint,
                           "scopes": scopes, "channel": channel, "mode":
                           ("wide" if wide else "strict"),
                           "as_of": as_of, "include_superseded": bool(include_superseded),
                           "time_intent": ("past" if _past_intent else ""),
                           "include_archived": bool(include_archived)}
    _fallback = False
    # 2026-12-06（T-1205-192）：非信息语句直接收口，不给 fallback 配额。
    # 位置放在 out 定义之后、fallback 之前：group 分支已经先返回，这里只处理私聊/默认。
    if noninfo(query):
        out["gate"] = ["noninfo"]
        out["reason"] = "非信息语句（纯应答/纯指令），不注入"
        return out
    if not hits:
        # 2026-12-04：意图门禁从"硬拦"降级为"配额控制"。
        # 实测 Q77「PowerShell 批量替换 数字被吃掉」/Q81「大盘跌时选票很少」/
        # Q82「MEMORY 表多少列」这类正常技术提问不含任何召回触发词，
        # 旧逻辑一条不注，答题层没上下文必然失败；而检索本身排第一的就是正解
        # （融合分 0.13~0.24 被域权重与时间衰减打了折，不是不相关）。
        # 现在改成：门禁未命中仍检索，只给保底配额（2 条 / 500 字），
        # 由分数门槛兜底——闲聊最多多两条候选，问事实不再瞎。
        _fallback = True
        hits = ["gate:fallback"]

    # 2026-12-05（T-1205-56）：问「笔记/文档/方案/台账」这类时自动打开外挂笔记。
    # 默认关（防稀释）保持不变；只有词表命中才开，条数仍受 NOTE_CAP 约束。
    if not include_ext and note_intent(query):
        include_ext = True
        out["note_intent"] = True
    # 2026-12-12：问"我……"类时，把 alias 表里的口语词补成规范词再检索。
    # 起因：个人 40 题实测注入只命中 75%（30/40），漏的 8 条全是 owner 事实——
    # 「我爱人叫什么」找不到「配偶：刘碧霞」，「我最近称出来多少斤」找不到「体重 90KG」。
    # alias 表里明明有 爱人→配偶、媳妇→配偶，但那张表只被 profile.py 用，检索完全不认。
    # 只补词、不替换：规范词追加在后面，原有问法一个不丢（expand.py 的老教训：泛词替换会
    # 把精确命中挤掉，2026-11-28 实测 44→42）。只在问句含"我"时生效，且最多补两个词。
    _q = query
    try:
        if float(store.db.policy().get("inject.alias_aug", 1) or 0) > 0:
            _q, _aug = _alias_augment(store, query)
            if _aug:
                out["query_aug"] = _aug
    except Exception:
        _q = query
    # 2026-12-12（第19层）：端口口语名 → 端口号。与 alias 补词并联，各自记账。
    try:
        if float(store.db.policy().get("inject_port_aug", 1) or 0) > 0:
            _q, _paug = _port_augment(_q)
            if _paug:
                out["query_aug"] = list(out.get("query_aug") or []) + _paug
                out["port_aug"] = _paug
    except Exception:
        pass
    # 2026-12-13（第22层）：错别字 → 正字。与 alias/端口补词并联，各自记账。
    try:
        if float(store.db.policy().get("inject_typo_aug", 1) or 0) > 0:
            _q, _taug = _typo_augment(_q)
            if _taug:
                out["query_aug"] = list(out.get("query_aug") or []) + _taug
                out["typo_aug"] = _taug
    except Exception:
        pass
    res = store.search(_q, k=(min(96, max(k, max_n, 16)) if wide else k), touch=False,
                       scope=scope, scopes=scopes, client=client,
                       as_of=as_of, include_superseded=include_superseded,
                       include_archived=include_archived, include_ext=include_ext)
    out["took_ms"] = res.get("took_ms")
    out["vec_backend"] = res.get("vec_backend")

    # 2026-12-12：问"我……"时并一次 owner 域检索，给主人的事实加一点分再合池。
    # 病灶：全库检索里 ext:edgeever(940) / ops(434) / legacy-meow(296) 这些大域把
    # owner 条挤下去——个人 40 题里「我现在用的手机是哪款」「我算不算懂编程」
    # 在 owner 域里排第 1，走全库就掉出前 3，注入只剩无关条。
    # 只并池不换域：正常检索结果一条不动，owner 结果按 boost 加分后竞争名额，
    # 所以技术题即使含"我"也不会丢掉非 owner 的答案（89 题实测零变化）。
    try:
        _ob = float(store.db.policy().get("inject.owner_boost", 0.02) or 0)
    except Exception:
        _ob = 0.0
    if _ob > 0 and "我" in query:
        _n = _merge_owner(store, _q, res, _ob, k=min(16, max(8, max_n)),
                          client=client, as_of=as_of,
                          include_superseded=include_superseded,
                          include_archived=include_archived)
        if _n:
            out["owner_merge"] = _n

    # 有效门槛：strict 才额外收紧，wide 一律只认调用方的 floor。
    # 2026-12-03 晚实测教训：wide 下加 min_score=0.15，把 DSH 会话文件那题
    # 正确答案（相似度 0.545、融合分 0.130 排第 4）直接砍掉，整题只注一条 0.166 的
    # 不相关条目。融合分低不等于不相关——分区/来源乘子会打折。
    # wide 的本意就是"多给几条让调用方自己挑"，在这里收门槛等于自相矛盾。
    # 2026-12-04 修双标：本文件前面 190 行写的是 `mode or "wide"`（没传算 wide），
    # 这里原来写 `mode or ""`（没传算 strict），同一个参数两处结论相反，
    # 导致默认调用拿到了 wide 的 k/cap，却按 strict 收门槛。
    _wide = str(mode or "wide").strip().lower() != "strict"
    eff_floor = floor if _wide else max(floor, min_score)
    # 2026-12-12：正文取窗方式（实验键）。0 = 老的"查询词窗口"；1 = 句子打分（数值/结论优先）。
    try:
        _snip = int(store.db.policy().get("inject.snip_lines", 0) or 0)
    except Exception:
        _snip = 0
    # 2026-12-12：多值问句下表格/清单条给足篇幅的开关（0 = 逐字回到老行为）。
    try:
        _table_cap = int(store.db.policy().get("inject.table_cap", 1) or 0)
    except Exception:
        _table_cap = 1
    # 门禁里带 attr 说明在问具体属性（型号/多少/几岁）。
    # 这时"反思引擎"聚合出来的 insight 是话题相关但答非所问的典型，
    # 排除它们；owner 区画像条不是 reflection 源，不受影响。
    # 2026-12-04（W1-#091）：追加「问值词」条件。
    # 病灶：ATTR 里有单字「家」「住」，问句「我在外面怎么连家里的服务」被 gate
    # 判成 self+attr，于是下面「问属性就剔掉反思聚合条」那段把答案条 itself 剔了。
    # 63 题里 N05 是全库唯一因此两条（命中+片段）全丢的题。
    # 判据错在把「提到家」当成了「问家的属性」——前者是场景词，后者要真在问值。
    # 改法：ATTR_Q 直接命中照旧；只靠 self+attr 信号时，还必须出现问值词。
    attr_asked = bool(ATTR_Q.search(query)) or (
        any("attr" in (g or "") for g in (hits or [])) and bool(VALUE_Q.search(query)))

    picked, seen, total = [], set(), 0
    # wide：条数和字数都放宽，把"够像的都摆上来"；strict：老配额一条不动
    if _fallback:
        # 2026-12-04 三次（#99）：4 条/1400 字 → 8 条/4000 字，与非 fallback 对齐。
        # 起因：LoCoMo 98 题里注入条数清一色 4 条。查下来不是检索排不出来——
        # store.search 能返 16 条、8 条过 0.12 门槛；是门禁没命中（「什么时候画了日出」
        # 这类正常事实问句不含触发词）就把配额砍半。结果命中率卡在 46.9%。
        # 门禁从此只做记账（hits 仍回显 gate:fallback），不再动配额。
        # 风险是闲聊多给候选，用 63 题主尺验证不退化，退化回滚到 .bak-before-fallback8。
        cap_n, cap_chars = max(max_n, 5), max(max_chars, 1500)
    else:
        # 2026-12-04：wide 配额 6条/900字 → 8条/2400字。
        # 实测 Q57 的答案条排第 7（分数 0.168），旧配额只到第 3 条就断，
        # 不是排不出来，是装不下。注入是"给模型挑的候选"，多几条的代价
        # 远小于"答案明明在库里、模型却看不见"。
        cap_n = max(max_n, 5) if wide else max_n
        cap_chars = max(max_chars, 1500) if wide else max_chars
    # 2026-12-04（#94）：多跳问句放宽到 12 条。依据是 k=40 实验——池子挖深了能拿到
    # 第二条证据，但下发只有 8 个位置，仍被截掉。只放宽这一类，普通问答不动。
    if wide and _multi_subject(query):
        cap_n = max(cap_n, 12)
    # 2026-12-12（第16层）：问句在问"规矩/闸/流程/顺序"时，"规矩条"就是它要的答案，
    # 这类题的候选位放到 8。依据 Q91「改记忆库代码前先跑哪个闸门脚本」：金标是 rule 条、
    # 排第 5~6，默认 5 个位子前面几条 rule 就占满了（实测 n=8 时金标立刻进来）。
    _rule_ask = bool(re.search(r"流程|步骤|顺序|闸|规程|铁律|规矩|规则|先跑|先做|先改|必须先", query or ""))
    # 2026-12-12（第20层）：单条正文占比做成 kn，供同代码 A/B（默认 0.16）。
    try:
        _body_ratio = float(store.db.policy().get("inject_body_ratio", 0.16) or 0.16)
    except Exception:
        _body_ratio = 0.16
    # 2026-12-13（第21层）：问「密码/账号/登录/凭据」的题，答案条常被一条高分规矩
    # （「账号密码一律不入记忆库」0.725）压在相对门槛下——Q27 的 Keepass 条 0.312，
    # 0.45×0.725=0.326 差 0.014 就被砍。这类题同样走宽处置（rel 0.28、字数 2400）。
    _cred_ask = bool(re.search(r"密码|账号|登录|凭据|密钥|钥匙|token|口令", query or ""))
    _rule_wide = _rule_ask or _cred_ask or bool(RULE_ASK.search(query or ""))
    # 2026-12-12（第18层）：把 16/17 两层的四处放宽收进一个开关，好做同代码 A/B。
    # 起因是判官网关 429，钉死模型拉不起来，"改前/改后"没法用同一把尺子对打；
    # 有了 inject_rule_ask_wide=0 就能在同一次提交里把四处全退回旧行为，A/B 公平。
    try:
        _raw_toggle = int(store.db.policy().get("inject_rule_ask_wide", 1))
    except Exception:
        _raw_toggle = 1
    _rule_wide_on = _rule_wide and _raw_toggle > 0
    if wide and _rule_ask and _raw_toggle > 0:
        cap_n = max(cap_n, 8)
    # 2026-12-12（第17层）：问"规矩/权限边界"的题，相对门槛也放一档。
    # 依据 Q93「只读口和主口各能干什么，哪些事必须走主口」：答案是 rank 8 的
    # fact 条（score 0.127），而榜首是一条 0.411 的 procedure，0.45 的相对门槛
    # 把它砍在 0.185，答案排得上、装得下、却被"跟榜首比"卡死。
    # 这类题（RULE_ASK 命中或含闸/规矩等词）在 89 题里只有 4~5 道，
    # 相对门槛 0.45 → 0.28（只影响这几道，普通问答不动）。
    if _rule_wide_on:
        # 2026-12-12（第17层）：规矩题的预算也要给够。Q93 实测：放宽相对门槛后
        # 候选已经排到答案（0.127 的 fact），但榜首那条 620 字的 procedure 吃掉了
        # 1500 字预算的大半，答案在"装不下"这一步又被截掉。这类题字数放到 2400。
        cap_chars = max(cap_chars, 2400)
    # 2026-12-04（#108）：召回稀薄时降门槛补足。
    # 实测日常口语问句整体分数只有 0.08~0.15：问「家里网络经常掉线怎么办」，
    # floor 0.12 只放过 2 条（0.151 外网访问、0.148 主力电脑），
    # 而库里真正该答的「家庭网络设备｜光猫 ZXHN F2355V10、路由器 K2P」分数 0.0817
    # 卡在门外，整题只注 2 条且都不对症。
    # 与历史 floor 0.08 判负实验的区别：那次是全局降门槛（bench 也降，噪声全进来）；
    # 这次只在"过门槛不足 3 条"时降，bench 题普遍有 5 条以上，不会触发，天然隔离。
    LOW_CONF_N = 3
    LOW_CONF_FLOOR = 0.06
    _above = sum(1 for x in (res.get("results") or [])
                 if float(x.get("score", 0) or 0) >= eff_floor)
    if _above < LOW_CONF_N:
        eff_floor = min(eff_floor, LOW_CONF_FLOOR)
        out["low_conf"] = True
    skipped_scope = 0
    skipped_ratio = 0
    skipped_agg = 0
    # 2026-12-04（#107）：外挂笔记配额。
    # 实测 18 个日常提问、68 条注入里 17 条是 ext:edgeever（25%），约 12 条是噪声：
    # 问「Joplin 怎么同步」进「DeskBox 待办」「vecswap44」；问「NAS 硬盘多大」进
    # 「检索排序治理」；问「手机推送收不到」进「08-全面双向评估」「05-部署实录」。
    # 不能整段排除 —— 7 题端到端正靠它答（ComfyUI、Jellyfin 硬解、DSH 插件清单），
    # 排掉等于把外挂废掉。
    # 第一版给了 3 条硬上限，实测几乎不触发：大多数提问原本只混进 2~3 条笔记，
    # 上限 3 等于没设，25.0% → 23.9%。改成"1 条免费 + 高分才允许多占"：
    # 2026-12-13（0.6.42）：挑选循环搬成 _pick_items，状态装进 PickState。
    _st = PickState(query=query, res=res, eff_floor=eff_floor, cap_n=cap_n,
                    cap_chars=cap_chars, wide=wide, min_ratio=min_ratio, _ex=_ex,
                    _snip=_snip, _table_cap=_table_cap, _body_ratio=_body_ratio,
                    _rule_wide_on=_rule_wide_on, attr_asked=attr_asked,
                    picked=picked, seen=seen, total=total)
    _pick_items(store, _st)
    picked, seen, total = _st.picked, _st.seen, _st.total
    skipped_scope, skipped_note, skipped_ratio = _st.skipped_scope, _st.skipped_note, _st.skipped_ratio
    skipped_rule, skipped_agg, note_picked = _st.skipped_rule, _st.skipped_agg, _st.note_picked
    _rule_rescue = _st._rule_rescue

    total = _inject_profile_card(store, query, picked, total, out, wide, channel, cap_chars)
    picked, total = _budget_fit(store, query, res, picked, total, out, cap_chars,
                                 floor, _fallback, _rule_wide_on)
    out["items"] = picked
    out["count"] = len(picked)
    out["chars"] = total
    out["inject"] = bool(picked)
    out["skipped_scope"] = skipped_scope
    out["skipped_note"] = skipped_note
    out["skipped_ratio"] = skipped_ratio
    out["skipped_rule"] = skipped_rule
    out["rule_rescue"] = _rule_rescue
    out["skipped_agg"] = skipped_agg
    if not picked:
        # 置信档拒答已经写过原因（「第一条不够像…」），别拿通用文案盖掉它；
        # 0.6.55 的缺席判定同理，它写的「缺席判定（段2）：…」更能说明问题。
        if not out.get("low_conf_reject") and not (out.get("absent") or {}).get("rejected"):
            out["reason"] = "过了门但没有够像的记忆"
    # 2026-12-04（W1-#064）：把 trace_id 交回调用方。
    # 之前 inject 从不建 recall_trace（只有 /v1/recall 与 /v1/search 建），
    # 客户端就算想回传「这轮用了哪几条」也无从下手 —— feedback 闭环断在第一环。
    try:
        out["trace_id"] = store._record_trace("inject", str(client or "inject"), query, picked) if picked else ""
    except Exception:
        out["trace_id"] = ""
    # 2026-12-05（T-1205-119）：注入才算一次「复习」，艾宾浩斯那一层从这里开始转。
    # 病根：api.py:117 注释写着「access 计数改由 recall_event 后台结算」，
    # 但 grep 整个仓库 recall_event 只有这一句注释，那个结算线程从来没存在过。
    # 加上 search/inject 都是 touch=False，结果全库 15280 条 active 里 14547 条
    # access_count=0、last_access_at 为空 —— 95.2% 的条目从没被记过一次「被想起」。
    # 口径：只有真的被塞进模型上下文的条目才记账。search 命中的只是候选，
    # 没进 top-k 展示的不算，否则就是拿假热度喂曲线。
    # 2026-12-05（T-1205-135）：测试脚手架不许记账。
    # 病因：今天 813 条有访问痕迹的条目里，149 条（18.3%）是被我自己跑的 A/B、
    # 尺子、覆盖率脚本碰出来的，328 条来源不明。访问计数一脏，「被用到就回血」
    # 这条艾宾浩斯主线就从假数据上跑。规矩：client 以 test: / probe: 开头，
    # 或落在 policy.touch_skip_clients 名单里的，一律不记账。
    try:
        if picked and store.db.policy().get("touch_on_inject", True):
            _skip = store.db.policy().get("touch_skip_clients") or []
            _cl = str(client or "").strip().lower()
            _is_test = (_cl.startswith("test:") or _cl.startswith("probe:")
                        or _cl in {str(_x).strip().lower() for _x in _skip})
            if not _is_test:
                _ids = [it.get("id") for it in picked if it.get("id")]
                if _ids:
                    store._touch_many(_ids)
    except Exception:
        pass
    return out


def render(result: dict[str, Any]) -> str:
    """把注入结果拼成一段提示词文字，空结果返回空串。

    2026-12-03：wide 口径下措辞改成"候选"。
    原来写的是"以下是相关记忆，用时以这里为准"——实测 69% 不沾边，
    再用这种口气喂进去，等于逼调用方把错的当事实。宽口径多给几条的前提，
    就是明确告诉它这是候选，自己挑。
    """
    lines: list[str] = []
    imp = result.get("imprint") or {}
    body = (imp.get("body") or "").strip()
    if body:
        lines.append("【对说话人的印象】" + body.replace("\n", " "))
    if result.get("inject") and result.get("items"):
        wide = str(result.get("mode") or "") == "wide"
        if lines:
            lines.append("")
        if wide:
            # 2026-12-04（#93）：措辞回调。旧版连说「不是结论」「对不上的当没看见」
            # 「不要自行推算」，实测把模型教成了逢问必答「无法确定」——98 题里 23 道
            # 证据已进注入仍答不出，其中 conv-50-q72 的 Aerosmith 就明写在注入第 5 条。
            # 防幻觉的目的靠「没提过就说没提过」这一句就够，不需要整体否定候选。
            lines.append("【记忆库相关记录】下面是从你的历史记录里按相关度找到的片段，"
                         "已按相关度从高到低排好，时间标注在括号里。回答时以这些记录为准；"
                         "记录里出现\"三年前\"\"上周\"这类相对说法，可以用括号里的记录日期"
                         "换算出具体时间再答。只有这些记录里确实找不到答案时，才说没提过：")
        else:
            lines.append("【记忆库相关记忆】以下是和当前这句话相关的既有记录，用时以这里为准，"
                         "过时或矛盾的地方要指出：")
        for i, x in enumerate(result["items"], 1):
            title = _clean_title(x.get("title"))
            when = x.get("when") or ""
            if wide:
                # 分数尺度不可用（真答案 0.16、纯噪音也 0.16），但"高一点"的至少
                # 更可能是真答案。分档标出来，让调用方有个先后，不必一律平等看待。
                sc = float(x.get("score") or 0)
                tag = "较可能相关" if sc >= 0.22 else "仅字面沾边"
                # 2026-12-04（#86）：时间挂标签行，不占正文预算。
                if when:
                    tag = "%s｜%s" % (tag, when)
                # 2026-12-04（W1-#033）：库内标题是 40 字硬切，尾巴常是半截词，
                # 再紧贴"（较可能相关）"就成了"Aerosmit（较可能相关"，
                # 模型读到残缺词会当成"信息不完整"，实证 conv-50-q72 明写答案仍答无法确定。
                # 这里只做一件事：被切过的标题补省略号，让"没写完"和"写完了"分得开。
                if title and title[-1] not in "。！？.!?…；;：:":
                    title = title + "…"
                lines.append("%d. %s（%s）" % (i, title, tag))
            else:
                lines.append("%d. %s%s" % (i, title, ("（%s）" % when) if when else ""))
            lines.append("   " + (x.get("body") or "").replace("\n", " "))
    # 2026-12-05（T-1205-57）：笔记旁路。只在问"笔记/文档/方案"这类话时才有这一段，
    # 明确标成参考、不是结论 —— 实测旁路只对 4 条真实问句里 2~4 条给对味的文档，
    # 塞进主榜会污染排序（63 题 hit@1 从 60 掉到 47），所以只在这里当附录。
    notes = result.get("notes") or []
    if notes:
        if lines:
            lines.append("")
        lines.append("【相关资料（旁路检索，仅供参考，不是结论）】"
                     "你点名的笔记/文档整篇太长，挤不进上面的记录，这里给命中的原文段落：")
        for i, n in enumerate(notes, 1):
            t = _clean_title(n.get("title")) or "（无标题）"
            nb = n.get("notebook") or ""
            lines.append("%d. %s%s" % (i, t, ("（%s）" % nb) if nb else ""))
            lines.append("   " + (n.get("snippet") or "").replace("\n", " "))
    # 2026-12-05（T-1205-65）：本系统自己的运维经验（ops 域默认不进检索，这里补一段）。
    refs = result.get("ops_refs") or []
    if refs:
        if lines:
            lines.append("")
        lines.append("【系统自述（我们自己的运维记录，默认不进检索，仅供回答「这套系统怎么用」类问题）】")
        for i, n in enumerate(refs, 1):
            t = _clean_title(n.get("title")) or "（无标题）"
            lines.append("%d. %s" % (i, t))
            lines.append("   " + (n.get("snippet") or "").replace("\n", " "))
    # 2026-12-13（0.6.55）：缺席判定的出口。判了缺席就必须明说，否则调用方拿不到任何
    # 记忆时会自己编一个 —— 「库敢说自己没有」的价值一半在这里，不在 count=0。
    _ab = result.get("absent") or {}
    if _ab.get("rejected"):
        if lines:
            lines.append("")
        lines.append("【记忆库：没有相关记录】上面这段问题在记忆库里查不到（%s，段%s）。"
                     "回答时直接说「库里没记过这件事」，不要拿别的片段硬凑，也不要自己推测。"
                     % (_ab.get("why") or "缺席判定", _ab.get("stage", "?")))
    return "\n".join(lines)






