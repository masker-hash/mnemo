"""查询扩展层（P1-7，2026-11-24）

三件事，只改 query、不动记忆正文：
1. fix_typos  —— 拼音/形近错字定向纠正（长词优先，只做已知映射，严禁全量拼音转换）
2. expand_synonyms —— 同义/上下位概念扩展（只扩一级，不做传递闭包）
3. is_personal —— 个人化询问识别（为后续 profile 前置预留）

词表来源：
- 内置通用词表（少而精，避免误伤）
- /data/user-dict.json（行业词由用户/我们补）
    {"typoMap": {"装俢": "装修"}, "synonyms": [["NAS", "群晖", "QNAP"]]}
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

# ---------------------------------------------------------------- 内置错字表
TYPO_MAP: dict[str, str] = {
    # 通用高频（拼音输入法）
    "以经": "已经", "在见": "再见", "布署": "部署", "因该": "应该", "做为": "作为",
    "按装": "安装", "重起": "重启", "秘钥": "密钥", "帐户": "账户", "登陆": "登录",
    "联接": "连接", "数剧": "数据", "配值": "配置", "配至": "配置", "文挡": "文档",
    "电恼": "电脑", "系通": "系统", "服物器": "服务器", "内寸": "内存", "存诸": "存储",
    "缓寸": "缓存", "算发": "算法", "检所": "检索", "并法": "并发", "进成": "进程",
    "调式": "调试", "运形": "运行", "编马": "编码", "错物": "错误", "异长": "异常",
    "日制": "日志", "报高": "报表", "供因商": "供应商", "客护": "客户", "偏号": "偏好",
    "咖非": "咖啡", "银航": "银行", "帐号": "账号", "己经": "已经", "末来": "未来",
    "分折": "分析", "判段": "判断", "准各": "准备", "问提": "问题", "方按": "方案",
    "优划": "优化", "性嫩": "性能", "稳顶": "稳定",
    # 本库高频领域词（装修 / NAS / 选股 / 硬件）
    "装俢": "装修", "装休": "装修", "预蒜": "预算", "墙步": "墙布", "欧亚": "欧雅",
    "备分": "备份", "倍份": "备份", "同步份": "同步备份", "快昭": "快照",
    "显咔": "显卡", "显佳": "显卡", "内在": "内存", "硬般": "硬盘",
    "尾般": "尾盘", "选古": "选股", "成交亮": "成交量", "量壁": "量比",
    "密马": "密码", "密玛": "密码", "密码器": "密码管理器",
    "打酣": "打鼾", "口苦": "口苦", "嘴巴干": "口干",
}

# 通用概念组：这些词几乎每篇记忆都出现，扩出来只会把"铁律/画像"长条抬上来
# （2026-11-24 实测：故障/解决两组吃掉全部预算，keepass 根本没扩进来，尺子从 12 掉到 11）
# 默认不参与扩展，只在 include_generic=True 时使用
GENERIC_GROUPS: list[list[str]] = [
    ["故障", "报错", "异常", "问题", "bug", "错误", "崩溃", "打不开", "弹不出来"],
    ["解决", "修复", "处理", "搞定", "修好", "排查", "治好"],
    ["偏好", "喜欢", "倾向", "习惯", "喜好"],
    ["记录", "记下", "备忘", "笔记", "notes"],
    ["任务", "待办", "todo", "事项", "安排", "计划任务"],
]

# 同义概念组（领域词，扩出来是"精准别名"，不是"通用词"）
CONCEPT_GROUPS: list[list[str]] = [
    # 密码 / 凭据（本库 Keepass 案例的直接抓手）
    ["密码", "密码管理器", "keepass", "口令", "密钥", "凭据", "账号"],
    # NAS / 存储 / 备份
    ["nas", "qnap", "ts-453b", "ts-x53b", "群晖", "存储服务器"],
    ["备份", "同步", "快照", "snapshot", "qsync", "robocopy", "反向备份"],
    # 网关 / 代理 / 模型
    ["网关", "代理", "magpie", "dsh", "端口", "gateway"],
    ["模型", "llm", "大模型", "推理", "本地模型"],
    # 选股
    ["尾盘", "选股", "盘口", "分时", "量比", "成交量", "涨速"],
    # 装修 / 材料
    ["装修", "施工", "硬装", "主材", "工地", "预算"],
    ["墙布", "墙纸", "乳胶漆", "壁布", "硬包"],
    ["板材", "环保板", "e0", "enf", "颗粒板", "多层板"],
    # 记忆库自身
    ["记忆库", "mnemo", "记忆", "检索", "召回", "遗忘"],
    # 硬件
    ["显卡", "gpu", "7900xtx", "显存", "内存", "主机"],
    # 睡眠 / 身体
    ["打鼾", "呼噜", "鼾声", "睡眠呼吸", "呼吸暂停"],
    # 问到"自己长什么样"（2026-12-07 T-392）：原先表里没有这组，"长什么样"扩出 0 个词，
    # 外形记忆在纯向量里排到 551 位、融合后掉出 12 名以外。只放"能把外形条捞出来"的词，
    # 不放"什么样"这种超高频词——它会命中"这东西什么样"之类的日常问句，白灌噪音。
    ["长什么样", "长啥样", "长相", "外貌", "外形", "样子", "打扮"],
]

# 个人化询问（后续接 profile 前置；现在只做标记）
PERSONAL_PATTERNS = [
    re.compile(r"我(的)?(孩子|儿子|女儿|小朋友|娃|小孩)"),
    re.compile(r"我(平时|平常|周末|日常)"),
    re.compile(r"我(喜欢|偏好|习惯|爱好)"),
    re.compile(r"我(的)?(账号|密码|凭据|密钥|key)"),
    re.compile(r"我(有|要|得)(什么|哪些)"),
    re.compile(r"(孩子|儿子|女儿|小朋友|娃)(多大|几岁|在哪|喜欢什么)"),
    re.compile(r"(我的)?(偏好|习惯|爱好)(是什么|有哪些)"),
    re.compile(r"(我家|公司|团队)(的)?"),
]


def _load_user_dict(data_dir: str | None) -> tuple[dict[str, str], list[list[str]]]:
    if not data_dir:
        return {}, []
    p = Path(data_dir) / "user-dict.json"
    if not p.exists():
        return {}, []
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}, []
    typo = {str(k): str(v) for k, v in (d.get("typoMap") or {}).items() if k != v}
    groups = [g for g in (d.get("synonyms") or []) if isinstance(g, list) and len(g) >= 2]
    return typo, groups


def _sorted_keys(d: dict[str, str]) -> list[str]:
    """长词优先，避免「数剧」先匹配导致「数剧库」没机会。"""
    return sorted(d.keys(), key=len, reverse=True)


def fix_typos(query: str, data_dir: str | None = None) -> tuple[str, list[str]]:
    """返回（纠正后的 query，替换记录）。只做定向替换，不做拼音转换。"""
    if not query:
        return query, []
    typo_user, _ = _load_user_dict(data_dir)
    merged = dict(TYPO_MAP)
    merged.update(typo_user)  # 用户词表优先
    out, applied = query, []
    for wrong in _sorted_keys(merged):
        if wrong and wrong in out:
            # 自反条目（错=对）自动忽略
            if merged[wrong] == wrong:
                continue
            out = out.replace(wrong, merged[wrong])
            applied.append(f"{wrong}->{merged[wrong]}")
    return out, applied


# ---------------------------------------------------------- 短专名归一（2026-11-28）
# 跟错字表分开：错字是"写错了"，别名是"说的另一个名字"，两件事。
# 规矩（踩过）：只能**专名对专名**，不许放泛词——泛词会把精确命中挤掉，
# 2026-11-28 试过"凡命中同义词组就追加"，pass@1 当场 44→42。
# 不进 typoMap 的原因：错字表是纯字符串替换，对英文缩写会把 result/summary 里的 su 一起换掉。
# 证据：主人问「SU 能不能自己写插件加功能」，SU 检第 10 名；换成 sketchup 立刻第 2 名。
ALIAS_MAP: dict[str, str] = {
    "su": "sketchup",
    "su2027": "sketchup 2027",
}
_EN_RE = re.compile(r"^[a-z0-9 ]+$", re.I)


def fix_aliases(query: str, data_dir: str | None = None) -> tuple[str, list[str]]:
    """把短专名换成库里的全称写法。英文缩写按词边界匹配，中文按原文包含。"""
    if not query:
        return query, []
    table = dict(ALIAS_MAP)
    try:
        if data_dir:
            p = Path(data_dir) / "user-dict.json"
            if p.exists():
                d = json.loads(p.read_text(encoding="utf-8"))
                for k, v in (d.get("aliasMap") or {}).items():
                    k, v = str(k).strip(), str(v).strip()
                    if k and v and k.lower() != v.lower():
                        table[k] = v
    except Exception:
        pass
    out, applied = query, []
    for k in sorted(table, key=len, reverse=True):  # 长键优先，su2027 不会被 su 先吃掉
        v = table[k]
        if not k:
            continue
        if _EN_RE.match(k):
            pat = re.compile(r"(?<![A-Za-z0-9])" + re.escape(k) + r"(?![A-Za-z0-9])", re.I)
            if pat.search(out):
                out = pat.sub(v, out)
                applied.append(f"{k}->{v}")
        elif k in out:
            out = out.replace(k, v)
            applied.append(f"{k}->{v}")
    return out, applied


# ---------------------------------------------------------- 问法改写成主题词（2026-12-10 S9）
# 为什么要这一层：S3–S8 在**排序侧**试了七组融合权重、覆盖度/标题三开关、同义扩展、
# BM25 换血、联想 cap，全部无所获或负收益；而剩下 7 道真漏全部指向**查询侧**——
# 主人说的是"那台机器/是不是在线/做动图哪个快"，库里存的却是"硬件基线/网关速查/FLUX"。
# 规矩（跟 S3-10 同义扩展学到的）：**只在窄条件下补一条主题词，不做全局同义扩写**；
# 补的必须是库里真实存在的规范词（不是同义词组），否则会把精确命中挤掉。
# 实测（79 题 / 个人 40 题，同一把尺子）：三条全开 59/72/73 → 62/75/76、30/36/38 → 31/37/39，
# 无一道变差；单条开：硬件 +1、网关 +2（Q12/Q57）、动图 +1（Q70）。
_RE_HW = re.compile(r"(电脑|机器|台式机|主机|Win11|win11|笔记本)")
_RE_CFG = re.compile(r"(配置|硬件|显卡|内存|cpu|CPU|处理器|主板|电源)")
_RE_GW = re.compile(r"(magpie|网关|gateway)", re.I)
_RE_ALIVE = re.compile(r"(在线|活着|通不通|连不上|掉线|健康|探针|端口)")
_RE_ANIM = re.compile(r"(动图|动画|视频生成|数字人|人物视频)")
_RE_FAST = re.compile(r"(最快|哪个好|推荐|工具|模型)")
# 2026-12-10（S13）：否决词。S9 的 hw 规则本来是给"电脑配置"这类问法用的，
# 但「机器」在主人嘴里也指 NAS（"存文件那台机器"）。实测它把「硬件基线 PC」塞进
# NAS 的问句里，导致档案层的「PC·内存 16GB」事实判断"主体在问句里出现过"，
# 于是 PC 基线被 top×1.05 抬到第 1，NAS 规格条（覆盖率 1.00/1.00）只能第 2。
# 所以：问句里出现别的设备（NAS/存文件/黑群/服务器…）时，hw 规则一律不补。
_RE_NOT_PC = re.compile(r"(存文件|存照片|备份那台|nas|NAS|黑群|威联通|QNAP|服务器)")

REWRITE_RULES: list[tuple] = [
    # 名字, 主语条件, 谓语条件, 补的主题词, 否决词（命中就不补，可缺省）
    ("hw", _RE_HW, _RE_CFG, "硬件基线 PC", _RE_NOT_PC),
    ("gw", _RE_GW, _RE_ALIVE, "速查 命令 API"),
    ("anim", _RE_ANIM, _RE_FAST, "FLUX Wan 视频生成"),
]


def _load_rewrite_rules(data_dir: str | None) -> list[tuple[str, re.Pattern, re.Pattern, str]]:
    """内置三条 + 可选 user-dict.json 的 rewriteRules：{name, subj:[词...], pred:[词...], extra:"规范词"}。

    文件里的规则排在前面（用户改的优先命中），同名的覆盖内置。文件坏了就当没有，绝不让服务起不来。
    """
    rules = list(REWRITE_RULES)
    if not data_dir:
        return rules
    p = Path(data_dir) / "user-dict.json"
    if not p.exists():
        return rules
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return rules
    out: list[tuple[str, re.Pattern, re.Pattern, str]] = []
    for x in (d.get("rewriteRules") or []):
        try:
            name = str(x.get("name") or "").strip()
            subj = "|".join(re.escape(str(w)) for w in (x.get("subj") or []) if str(w).strip())
            pred = "|".join(re.escape(str(w)) for w in (x.get("pred") or []) if str(w).strip())
            extra = str(x.get("extra") or "").strip()
            veto_words = [str(w) for w in (x.get("veto") or []) if str(w).strip()]
            if not (subj and pred and extra):
                continue
            subj_re = re.compile("(%s)" % subj, re.I)
            pred_re = re.compile("(%s)" % pred, re.I)
            if veto_words:
                veto_re = re.compile("(%s)" % "|".join(re.escape(w) for w in veto_words), re.I)
                out.append((name or "file", subj_re, pred_re, extra, veto_re))
            else:
                out.append((name or "file", subj_re, pred_re, extra))
        except Exception:
            continue
    names = {r[0] for r in out}
    rules = out + [r for r in rules if r[0] not in names]
    return rules


def rewrite_query(query: str, data_dir: str | None = None) -> tuple[str, list[str]]:
    """把口语问法补成库里的规范词。命中条件很窄：主语词与谓语词同时出现才补，且只补一次。"""
    if not query:
        return query, []
    out, applied = query, []
    for rule in _load_rewrite_rules(data_dir):
        name, subj, pred, extra = rule[0], rule[1], rule[2], rule[3]
        veto = rule[4] if len(rule) > 4 else None
        if extra in out:
            continue
        if veto is not None and veto.search(out):
            continue
        if subj.search(out) and pred.search(out):
            out = out + " " + extra
            applied.append(name)
    return out, applied


def _index(groups: list[list[str]]) -> dict[str, set[str]]:
    idx: dict[str, set[str]] = {}
    for g in groups:
        for w in g:
            k = str(w).strip().lower()
            if not k:
                continue
            s = idx.setdefault(k, set())
            for o in g:
                o = str(o).strip()
                if o and o.lower() != k:
                    s.add(o)
    return idx


def expand_synonyms(
    query: str,
    data_dir: str | None = None,
    max_tokens: int = 12,
    per_group: int = 3,
    include_generic: bool = False,
) -> list[str]:
    """返回额外要检索的词（不含原 query 已有的）。只扩一级，每组最多 per_group 个。

    分组配额的原因：单个通用组（故障/解决）能一次吃掉全部预算，
    让后面的领域组（密码→keepass、备份→同步）永远扩不出来。
    """
    if not query or max_tokens <= 0:
        return []
    _, groups_user = _load_user_dict(data_dir)
    groups = CONCEPT_GROUPS + groups_user
    if include_generic:
        groups = GENERIC_GROUPS + groups
    idx = _index(groups)
    q = query.lower()
    out: list[str] = []
    seen: set[str] = set()
    for key, alts in idx.items():
        if key not in q:
            continue
        got = 0
        # 2026-11-24 修：原为 sorted(alts, key=len, reverse=True)。alts 来自 _index 的 set，
        # 长度相同的词顺序取决于 Python 随机哈希种子，跨进程不固定 —— 实测同一句
        # "墙布品牌欧亚"三次分别扩出 墙纸/壁布/硬包，检索结果跟着变（同一库同一查询不可复现）。
        # 这里在长度之外补一个字典序，保证任何进程、任何重启都扩出同一组词。
        for a in sorted(alts, key=lambda x: (-len(x), x)):
            al = a.lower()
            if al in q or al in seen:
                continue
            seen.add(al)
            out.append(a)
            got += 1
            if got >= per_group or len(out) >= max_tokens:
                break
        if len(out) >= max_tokens:
            break
    return out


def is_personal(query: str) -> bool:
    if not query:
        return False
    return any(p.search(query) for p in PERSONAL_PATTERNS)


def stats(data_dir: str | None = None) -> dict:
    typo_user, groups_user = _load_user_dict(data_dir)
    return {
        "typo": len(TYPO_MAP) + len(typo_user),
        "concepts": len(CONCEPT_GROUPS) + len(groups_user),
        "personal_patterns": len(PERSONAL_PATTERNS),
    }
