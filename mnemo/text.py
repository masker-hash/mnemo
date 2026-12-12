"""文本处理：规范化、指纹、实体抽取、类型/重要性启发式、FTS 查询构造。

这里的启发式不是"拍脑袋"，每一处都对应检索或遗忘链路里的一个真实需求：
- 指纹用于写入去重（Mem0 的 ADD/UPDATE/NOOP 语义里最便宜的一档）；
- 实体用于"联想"边（A-MEM 的 Zettelkasten 链接）；
- 类型用于遗忘豁免（偏好/身份类记忆不该被淘汰）；
- 重要性用于遗忘的稳定度 S（见 forgetting.py）。
"""
from __future__ import annotations

import hashlib
import re
import unicodedata
from functools import lru_cache

_CJK = r"\u4e00-\u9fff"
_PUNCT_RE = re.compile(r"[^\w%s]+" % _CJK)
_SPACE_RE = re.compile(r"\s+")

LATIN_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9_\-\.]{1,40}")
NUM_UNIT_RE = re.compile(r"\d+(?:\.\d+)?\s?(?:%|GB|TB|MB|KB|mm|cm|m|kg|g|℃|°C|W|V|A|dpi|px|Hz|K|元|块|米|天|小时|分钟)?")
QUOTED_RE = re.compile(r"[「『“\"《【]([^」』”\"》】]{2,40})[」』”\"》】]")

STOPWORDS = {
    "the", "a", "an", "and", "or", "of", "to", "in", "is", "it", "for", "on", "with",
    "this", "that", "be", "are", "was", "were", "as", "at", "by", "from", "你好", "然后",
    "就是", "可以", "需要", "一个", "这个", "那个", "我们", "你们", "他们", "什么", "怎么",
}

PREFERENCE_MARKERS = ("偏好", "喜欢", "以后", "记住", "别忘了", "不要", "别再", "习惯", "要求", "必须", "永远", "一律")
PROCEDURE_MARKERS = ("步骤", "流程", "做法", "命令", "脚本", "部署", "配置", "先", "再", "最后", "how to", "step")
IDENTITY_MARKERS = ("我是", "我的名字", "叫我", "生日", "住址", "家人", "职业")
RULE_MARKERS = ("铁律", "规则", "禁止", "务必", "一定", "always", "never", "must")
NEGATION_MARKERS = ("不再", "已改为", "改成", "改为", "现在改", "换成", "废弃", "作废", "取消", "停止使用")

# 同一件事的两种叫法，只收明确同义的。库里正经词表是 preference；
# 题库语料、外部适配器常写 pref，别让它因此丢掉 preference 的待遇。
KIND_ALIASES = {
    "pref": "preference",
    "prefs": "preference",
    "preferences": "preference",
    "prefer": "preference",
}


def _normalize_uncached(text: str) -> str:
    t = unicodedata.normalize("NFKC", text or "").lower()
    t = _PUNCT_RE.sub(" ", t)
    return _SPACE_RE.sub(" ", t).strip()


# 2026-12-07（T-287）：normalize 是纯函数，但一次检索要调 2000 多次。
# 容器内剖面：3 次检索里 normalize 6084 次、正则 sub 26142 次，累计 133ms/次检索，
# 占单次耗时的一到两成——全是把同一批标题/正文反复归一化。
# 加进程内缓存（上限 6.5 万条，够装全库标题+常用正文），参数非 str 先转 str，
# 避免 list/None 传进来直接抛 unhashable。
@lru_cache(maxsize=65536)
def _normalize_cached(text: str) -> str:
    return _normalize_uncached(text)


def normalize(text: str) -> str:
    if not isinstance(text, str):
        text = "" if text is None else str(text)
    return _normalize_cached(text)


def content_hash(text: str) -> str:
    return hashlib.sha256(normalize(text).encode("utf-8")).hexdigest()


def clip(text: str, limit: int = 20000) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit] + "…"


def detect_kind(content: str, explicit: str | None = None) -> str:
    if explicit:
        # 2026-12-10（S-1234）：显式 kind 先过别名表。
        # 起因是题库接入：语料里写的是 pref，库里正经叫 preference，两边都"没错"，
        # 但 pref 拿不到 preference 的待遇（重要性评分 +0.12、半衰期 180 天），
        # 同一套语料 118 条里 19 条吃亏，@1 从 43.5% 掉到 35.5%。
        # 只映射明确同义的几种，不猜别的；其余原样保留（库里实际在用 21 种 kind，
        # 比 KIND_LIST 那 8 种多得多，硬校验会把 lesson/conclusion/diary 这类直接打回去）。
        return KIND_ALIASES.get(str(explicit).strip().lower(), explicit)
    c = content or ""
    low = c.lower()
    if any(m in c for m in IDENTITY_MARKERS):
        return "identity"
    if any(m in c for m in PREFERENCE_MARKERS):
        return "preference"
    if any(m in c for m in RULE_MARKERS):
        return "rule"
    if any(m.lower() in low for m in PROCEDURE_MARKERS):
        return "procedure"
    return "fact"


def score_importance(content: str, kind: str, explicit: float | None = None) -> float:
    """返回 0..1。若调用方给的是 1..5（Mnemon 口径），自动换算。"""
    if explicit is not None:
        v = float(explicit)
        return max(0.02, min(1.0, v / 5.0 if v > 1.0 else v))
    c = content or ""
    s = 0.45
    if any(m in c for m in RULE_MARKERS):
        s += 0.2
    if any(m in c for m in PREFERENCE_MARKERS):
        s += 0.1
    if kind in ("identity", "preference", "rule"):
        s += 0.12
    if NUM_UNIT_RE.search(c):
        s += 0.08
    if len(c) > 180:
        s += 0.06
    if len(c) < 8:
        s -= 0.1
    return max(0.02, min(1.0, round(s, 3)))


# 2026-12-05（T-1205-120）：实体抽取要挡垃圾词。
# 起因：查 entity 边 8077 条，一半（4031 条）是垃圾——`share` 1070 条（NAS 路径 /share/... 抽出来的）、
# `unit` 360、`cachedev3_data` 339、`jpg` 205、`png` 124、`2026` 92、`12` 30。
# 这些词每出现一次就给两条毫无关系的记忆连一条边，而联想加分（graph_bonus=0.8）
# 正是沿这些边扩散的。实测把这批边删掉后，边表 18686→14655，真记忆覆盖
# 858→859 几乎不变，63 题尺子仍 63/63 —— 说明删掉的是纯冗余。
_JUNK_ENTITY = {
    "share", "unit", "jpg", "jpeg", "png", "gif", "webp", "pdf", "docx", "xlsx", "md",
    "json", "jsonl", "txt", "log", "py", "ps1", "psm1", "bat", "vbs", "exe", "zip", "tar", "gz",
    "homes", "staging", "container", "containers", "users", "app", "apps", "data", "tmp",
    "temp", "var", "etc", "usr", "opt", "root", "vol", "vol1",
    "doubao", "default", "user", "new", "chat", "chats", "session", "sessions",
    "http", "https", "www", "com", "cn", "org", "html", "php",
    "hello", "hi", "ok", "yes", "no", "the", "and", "for", "with", "this", "that",
    "have", "has", "had", "was", "were", "are", "is", "be", "not", "you", "your",
    "read", "write", "file", "files", "test", "line", "lines",
}
_DATE_ONLY = re.compile(r"^\d{1,4}([-/:.]\d{1,2}){0,3}$")
_CACHEVOL = re.compile(r"^cachedev\d+_data$")


def _is_junk_entity(tok: str) -> bool:
    """纯日期、路径碎片、文件后缀、超短英文——都不该当实体去连边。"""
    x = (tok or "").strip().lower()
    if not x:
        return True
    if x in _JUNK_ENTITY:
        return True
    if _DATE_ONLY.match(x):
        return True
    if _CACHEVOL.match(x):
        return True
    # 长度 ≤3 的纯英文（ofm、nas 这类缩写留不住语义，连边只会拉错）
    if re.fullmatch(r"[a-z]{1,3}", x):
        return True
    return False


def extract_entities(content: str, limit: int = 12) -> list[str]:
    c = content or ""
    out: set[str] = set()
    for m in QUOTED_RE.finditer(c):
        out.add(m.group(1).strip())
    for m in LATIN_TOKEN_RE.finditer(c):
        tok = m.group(0).lower().strip(".-_")
        if len(tok) >= 2 and tok not in STOPWORDS and not _is_junk_entity(tok):
            out.add(tok)
    for m in NUM_UNIT_RE.finditer(c):
        tok = m.group(0).strip()
        if len(tok) >= 2 and any(ch.isdigit() for ch in tok) and not _is_junk_entity(tok):
            out.add(tok)
    # 中文专名：取连续 2~6 字片段中带"型号/项目/库/系统/插件/网关/服务"等后缀的
    for m in re.finditer(r"([%s]{2,8}(?:型号|项目|记忆库|向量库|网关|插件|服务|系统|面板|仓库))" % _CJK, c):
        out.add(m.group(1))
    items = [x for x in sorted(out, key=lambda x: (-len(x), x)) if not _is_junk_entity(x)]
    return items[:limit]


def has_negation(content: str) -> bool:
    return any(m in (content or "") for m in NEGATION_MARKERS)


# --------------------------------------------------------------------------- 中文分词
# 起因（2026-11-28）：fts_query 原来用 query.split(" ") 切词，但中文问句没有空格，
# 整句被包成一个十几字的短语，trigram 要求它原样连续出现 → 必然 0 命中。
# 实测 60 题里 38 题的 FTS 通道返回空。改用 jieba 按词切。
# jieba 延迟加载：首次调用约 2.7 秒（NAS 上），不在模块导入时付这个代价；
# 未安装时自动退回旧的空格切分，行为与改造前完全一致。
_JIEBA = None
_JIEBA_READY = False

# LIKE 通道用的虚词过滤：这些词几乎出现在任何问句里，留着会命中全库、把通道冲成噪声。
LIKE_STOP = STOPWORDS | {
    "怎么", "什么", "哪个", "哪些", "多少", "几点", "如何", "为什", "么样", "到底",
    "以后", "现在", "这台", "那台", "分别", "是不", "不是", "有没", "没有", "还是",
    "或者", "但是", "因为", "所以", "如果", "的话", "一下", "我们", "你们", "他们",
    "知道", "告诉", "请问", "可以", "能不", "不能", "应该", "需要", "有什", "是什",
    # 2026-12-07（T-295）：时间/频度虚词也算停用词。
    # 实测「备份多久跑一次」：like 通道按「多久」「一次」命中「记忆库多久清理一次｜365 天保留…」，
    # 把真正写着「备份」的心跳条压到第 4——问题不是关键词不够，是虚词被当成实词参与打分。
    # 这几个词不指任何实体，去掉后 like 只剩「备份」，问的是备份就落在备份上。
    "多久", "一次", "几次", "多长时间", "隔多久", "大概多久",
}


def _has_cjk(s: str) -> bool:
    return any("\u4e00" <= c <= "\u9fff" for c in s)


def _get_jieba():
    """延迟加载 jieba；失败只尝试一次，之后一直返回 None（退回空格切分）。"""
    global _JIEBA, _JIEBA_READY
    if not _JIEBA_READY:
        _JIEBA_READY = True
        try:
            import jieba as _jb

            _jb.setLogLevel(60)
            _JIEBA = _jb
        except Exception:
            _JIEBA = None
    return _JIEBA


_TYPO = None
_TYPO_READY = False


def _get_typo() -> dict[str, str] | None:
    """懒加载用户错别字表（/data/user-dict.json 的 typoMap）。失败只试一次，之后不替换。

    只加载一次、不看 mtime：这张表很少改，改完重启容器即可。
    每题都 stat 一次文件没必要。
    """
    global _TYPO, _TYPO_READY
    if not _TYPO_READY:
        _TYPO_READY = True
        try:
            import json as _json
            import os as _os

            from .config import data_root as _dr

            p = _os.path.join(_dr(), "user-dict.json")
            with open(p, encoding="utf-8") as fh:
                d = _json.load(fh)
            t = {str(k): str(v) for k, v in (d.get("typoMap") or {}).items()
                 if k and v and str(k) != str(v)}
            _TYPO = t or None
        except Exception:
            _TYPO = None
    return _TYPO


def apply_typo(text: str) -> str:
    """把问句里的错别字换成正字。

    A 方案第二段（2026-11-28）：错的写法该在**查询侧**纠正，不该在索引侧展开。
    之前把「备分」写进 343 条记忆的问法列，等于给泛词扩容，反而更难分辨；
    查询时把「备分策略」纠正成「备份策略」，就只剩真正讲备份的 7 条去比。
    长键优先替换，避免「端口号」先被「端口」吃掉一半。
    """
    t = _get_typo()
    if not t or not text:
        return text
    for k in sorted(t, key=len, reverse=True):
        if k in text:
            text = text.replace(k, t[k])
    return text


def segment_terms(text: str, minlen: int = 3, stop: set | None = None) -> list[str]:
    """把问句切成检索词：中文走 jieba，含中英混写的段也能切开；英文/数字段按空格原样。

    minlen 是该通道能接受的最短词长：
      - FTS 走 trigram 索引，<3 字符查不到 → minlen=3
      - LIKE 是子串匹配，2 字词也能用 → minlen=2
    stop 命中即丢弃。返回去重保序的列表。
    归一化后先跑一遍错别字纠正（apply_typo），再进行切词。
    """
    q = apply_typo(normalize(text))
    if not q:
        return []
    jb = _get_jieba()
    raw: list[str] = []
    for seg in q.split(" "):
        if not seg:
            continue
        if _has_cjk(seg) and jb is not None:
            try:
                raw.extend(w for w in jb.cut(seg) if w and w.strip())
            except Exception:
                raw.append(seg)
        else:
            raw.append(seg)
    out: list[str] = []
    seen: set[str] = set()
    for w in raw:
        w = w.strip()
        if not w or len(w) < minlen or w in seen:
            continue
        if stop and w in stop:
            continue
        seen.add(w)
        out.append(w)
    return out


_SYN = None
_SYN_READY = False


def _get_synonyms() -> list[list[str]] | None:
    """懒加载同义词组（/data/user-dict.json 的 synonyms）。与错字表同一份文件，只读一次。"""
    global _SYN, _SYN_READY
    if not _SYN_READY:
        _SYN_READY = True
        try:
            import json as _json
            import os as _os

            from .config import data_root as _dr

            p = _os.path.join(_dr(), "user-dict.json")
            with open(p, encoding="utf-8") as fh:
                d = _json.load(fh)
            gs = [[normalize(str(w)) for w in g if str(w).strip()]
                  for g in (d.get("synonyms") or [])]
            _SYN = [g for g in gs if len(g) >= 2] or None
        except Exception:
            _SYN = None
    return _SYN


def syn_expand_terms(query: str, minlen: int = 3, cap: int = 3) -> list[str]:
    """问句命中了某个同义词组，就把该组里够长的写法补进检索词。

    为什么需要（2026-11-28 实测发现）：
      trigram 索引只认 3 字以上，「映射」「卡死」这种 2 字词进不去。
      整句恰好只有 2 字词时 fts_query 直接返 None，FTS 通道等于**没开**——
      Q58「E 盘那几个目录分别映射到 CD 几点几」就是这样，全程只有向量和 like 在跑。
      同义词组里往往有更长的说法（「卷映射」「写锁泄漏」），补进去就能救回来。
    """
    gs = _get_synonyms()
    if not gs:
        return []
    q = normalize(apply_typo(query))
    out: list[str] = []
    for g in gs:
        if any(w and w in q for w in g):
            for w in g:
                if len(w) >= minlen and w not in q and w not in out:
                    out.append(w)
    return out[:cap]


def fts_query(query: str) -> str | None:
    """构造 FTS5 trigram 查询；全部词 <3 字符时返回 None（trigram 无法命中）。

    词全被 3 字门槛滤空时，用同义词组里够长的写法兜底——
    否则整句只有 2 字词（Q58 那种）时 FTS 通道根本不参与，白白少一路证据。
    兜底**只在滤空时**做：常态追加实测会污染已有 fts 查询（Q47/Q63 掉分）。

    2026-12-01 修：jieba 把「成长日记」切成「成长」+「日记」，两个 2 字词全被
    3 字门槛丢掉，只剩句中年份「2026」——fts 通道退化成按年份匹配，命中 385 条
    噪声、目标排到第 132 名，拿条目自己的标题都搜不到自己。现在先把相邻中文短词
    拼成 >=3 字的短语再过滤。
    """
    raw = segment_terms(query, minlen=2)
    merged = _merge_cjk_short(raw)
    terms = [w for w in merged if len(w) >= 3 and not _YEAR_RE.fullmatch(w)]
    if not terms:
        terms = syn_expand_terms(query, minlen=3)
    if not terms:
        return None
    # 每个词用引号包成短语，OR 合并（trigram 下短语匹配即"包含该子串"）
    return " OR ".join('"%s"' % t.replace('"', "") for t in terms[:8])


# 四位年份：全库 738 条里几百条都含，bm25 几乎全是 -0.0000，零区分度。
# 留在 fts 查询里会把「成长日记 2026-11-22」这类问法的整条通道让给年份噪声
# （实测命中 385 条、目标排到第 132 名）。年份交给 like/向量通道兜底。
_YEAR_RE = re.compile(r"(?:19|20)\d{2}")


def _merge_cjk_short(raw: list[str]) -> list[str]:
    """把相邻的中文短词（<3 字）拼成短语，让 trigram 能命中。

    trigram 最少 3 字符起查，而 jieba 常把 4 字词切成两个 2 字词
    （成长日记→成长+日记、账号密码→账号+密码），不拼接等于整词丢失。
    非中文词（数字/英文）不参与拼接，原样交给调用方按长度过滤。
    """
    out: list[str] = []
    buf = ""
    for w in raw:
        w = (w or "").strip()
        if not w:
            continue
        cjk = any("\u4e00" <= ch <= "\u9fff" for ch in w)
        if cjk and len(w) < 3:
            buf += w
            if len(buf) >= 3:
                out.append(buf)
                buf = ""
        else:
            if buf:
                if len(buf) >= 3:
                    out.append(buf)
                buf = ""
            out.append(w)
    if buf and len(buf) >= 3:
        out.append(buf)
    return out


def summarize_extract(content: str, max_sentences: int = 3, max_chars: int = 420) -> str:
    """无 LLM 时的确定性摘要：取信息密度最高的句子（含数字/专名/规则词优先）。"""
    c = (content or "").strip()
    if len(c) <= max_chars:
        return c
    parts = [p.strip() for p in re.split(r"(?<=[。！？；\n\.\!\?;])", c) if p.strip()]
    scored: list[tuple[float, str]] = []
    for idx, p in enumerate(parts[:60]):
        s = len(p) ** 0.5
        if NUM_UNIT_RE.search(p):
            s += 2
        if any(m in p for m in RULE_MARKERS + PREFERENCE_MARKERS):
            s += 1.5
        if idx < 3:
            s += 1
        scored.append((s, p))
    picked = [p for _, p in sorted(scored, key=lambda x: -x[0])[:max_sentences]]
    picked.sort(key=lambda p: parts.index(p) if p in parts else 0)
    text = "".join(picked)
    return text[:max_chars]


def index_tokens(text: str, minlen: int = 2, cap: int = 0) -> str:
    """给 fts2 用的索引文本：jieba 切词后按空格拼回。

    为什么不用 unicode61 直接吃原文：它不认中文词边界，整段被当成一个 token，
    查「备份」永远匹配不上。先切好词再用空格隔开，等于把词边界显式交给索引。
    minlen=2 丢掉单字（单字命中面太宽，bm25 里纯噪声）。
    """
    t = normalize(text or "")
    if not t:
        return ""
    out: list[str] = []
    seen: set[str] = set()
    for w in segment_terms(t, minlen=1):
        w = w.strip()
        if len(w) < minlen or w in seen:
            continue
        seen.add(w)
        out.append(w)
        if cap and len(out) >= cap:
            break
    return " ".join(out)
