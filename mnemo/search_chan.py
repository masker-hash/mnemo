"""search_chan

十一号通道各自的召回函数（fts/like/title/title_x/term/exp/chunk/opsd/rare/recent_important）与图上扩散。

2026-12-13（结构收口第二刀）：从 search_ops.py 的 SearchMixin 整段搬出，
方法体一字未改（含注释与 4 空格缩进）。搬的目的是让"改一路通道只看一个文件"，
不是改行为。入口仍是 MemoryStore(ShortMixin, SearchMixin)，SearchMixin 由各 mixin 组合。
"""
from __future__ import annotations

import json  # noqa: F401
import re  # noqa: F401
import threading
import time  # noqa: F401
from typing import Any  # noqa: F401

from .storekit import *  # noqa: F401,F403
from .storekit import RULE_INTENT_Q_RE  # noqa: F401


# alias 通道的累计计数（进程级，重启清零）。只为观察通道有没有真在干活，
# 不参与任何评分——放在模块级是为了 /health 能直接读，不用再进 store。
_ALIAS_LOCK = threading.Lock()
_ALIAS_STATS = {"calls": 0, "hit": 0, "hard": 0, "soft": 0, "max_score": 0}


def alias_stats() -> dict[str, int]:
    with _ALIAS_LOCK:
        return dict(_ALIAS_STATS)


class ChanMixin:
    def _graph_expand(self, fused: dict[str, float], chan_trace: dict[str, dict],
                      policy: dict[str, Any]) -> None:
        """图上扩散（联想）限幅版：R4 从 search() 里原样摘出（2026-11-24 的规则，未改行为）。

        为什么要限幅：不限幅时，联想条目的 bonus 会把"向量第 4~8 名"抬到高于
        "向量第 1 名"，正确答案被挤出 top3。规则是「任何联想加成后的总分，
        不得超过 直接命中（融合后、未加图）最高分 × graph_cap_ratio」这条天花板，
        触顶就不再给；触顶被截断的条在 chan_trace 上打 graph_capped=1，方便事后核对
        "是没联想上，还是联想上但被压住了"。

        入参 policy 会读四个键（都有默认，缺了不炸）：
            graph_cap_ratio 0.55 / graph_seeds 3 / graph_min_weight 0.5 / graph_bonus（回落到 self.s.graph_bonus）

        副作用（为了不给调用方复制大字典）：直接改 fused（加 bonus）与 chan_trace（写 graph 名次）。
        注意：本方法不做"纯联想条排到直接命中之后"的排序，那件事在 search() 尾段的 _graph_only 里。
        """
        direct_max = max(fused.values()) if fused else 0.0
        cap_ratio = float(policy.get("graph_cap_ratio", 0.55))
        seed_n = max(1, int(policy.get("graph_seeds", 3)))
        seed_min_w = float(policy.get("graph_min_weight", 0.5))
        ceiling = direct_max * cap_ratio
        graph_hits: dict[str, float] = {}
        if direct_max > 0 and ceiling > 0:
            seeds = sorted(fused.items(), key=lambda x: -x[1])[:seed_n]
            for mid, base in seeds:
                for e in self._neighbors(mid, limit=6, min_weight=seed_min_w):
                    bonus = float(policy.get("graph_bonus", self.s.graph_bonus)) * base * float(e["weight"]) * 0.6
                    graph_hits[e["other_id"]] = max(graph_hits.get(e["other_id"], 0.0), bonus)
        for mid, bonus in graph_hits.items():
            room = ceiling - fused.get(mid, 0.0)
            if room <= 0:
                continue  # 已达天花板，不再加码（防止越权）
            applied = min(bonus, room)
            fused[mid] = fused.get(mid, 0.0) + applied
            chan_trace.setdefault(mid, {})["graph"] = 1
            if applied < bonus:
                chan_trace[mid]["graph_capped"] = 1

    def _chan_alias(self, q: str, where: str, params: list[Any], scope: str | None,
                    scopes: list[str] | None, limit: int, policy: dict) -> dict:
        """声明式问法通道（0.6.61）：拿问句直接比「记忆自己写的问法」。

        为什么非要单开一条：0.6.60 把「问法：A、B」搬进了 fts 的 questions 列，索引里
        确实有原句（实测卡片 questions 里就有「我身体有什么毛病」），但查的时候
        `fts_query` 会 jieba 切词再拼短语，实际发出去的是 `"身体什么"`——索引存的是原句，
        查询从不拿原句去对。于是这条通道绕过切词，直接比字面（alias.score: 3 一字不差 /
        2 问法整段在问句里 / 1 二元组覆盖率达标）。

        数据源 mem_alias 很小（只有自己声明过问法的记忆才有行），整表缓存 `alias.ttl_s`
        秒（默认 60）；写完一条记忆时 write_ops 会顺手刷表，所以最多滞后一分钟。
        `alias.on=0` 整条通道关。

        返回 `{"alias": [...]}`，顺序就是档位顺序（catch 由 RRF 权重 `channel_weights.alias`
        决定，默认 3.0——它比向量近邻硬：用户问的话正是库自己写的入口）。
        """
        if str(policy.get("alias.on", 1) or 0) in ("0", "false", "off"):
            return {}
        ttl = float(policy.get("alias.ttl_s", 60) or 60)
        cov = float(policy.get("alias.cov", 0.75) or 0.75)
        now = time.time()
        cache = getattr(self, "_alias_cache", None)
        if not cache or now - cache[0] > ttl:
            rows: list[tuple[str, str]] = []
            try:
                rows = [(r["mid"], r["phrase"]) for r in
                        self.db.q("SELECT mid, phrase FROM mem_alias")]
            except Exception as exc:              # 老库没这张表 → 通道静默停用
                log.warning("alias channel skipped: %s", exc)
                rows = []
            cache = (now, rows)
            self._alias_cache = cache
        from .alias import best
        hits = best(q, cache[1], cov=cov, cap=min(int(limit or 150), 40))
        # 计数放在 return 之前：calls 要能看见"查了但没人答得上"的空转，
        # 只有命中才 +1 的话，覆盖率永远显示 100%，全是假象。
        with _ALIAS_LOCK:
            _ALIAS_STATS["calls"] += 1
            if hits:
                _ALIAS_STATS["hit"] += 1
                _ALIAS_STATS["max_score"] = max(_ALIAS_STATS["max_score"], max(s for _, s in hits))
        if not hits:
            return {}
        # 分两档给：
        #   alias      —— 档位 3/2（一字不差、或问法整段在问句里）：**硬命中**，
        #                 融合层会给它们设一个分数下限（alias.floor），落在结果最前。
        #   alias_soft —— 档位 1（二元组覆盖率达标）：只当一条低权重通道投票，不许抢位。
        # 为什么不一锅端：覆盖率 0.75 是"改了一两个字"的兜底，宽松就必然误伤；
        # 而「我身体有什么毛病」这种一字不差的声明，是库自己在说"就问这句"。
        hard = [mid for mid, s in hits if s >= 2]
        soft = [mid for mid, s in hits if s < 2]
        # 2026-12-14（0.6.73）：alias 通道到底有没有用，一直只能靠抽测猜。这里累计计数，
        # /health 的 alias_channel 直接读——hard 进过结果没有、soft 只是投票，一眼可见。
        with _ALIAS_LOCK:
            if hard:
                _ALIAS_STATS["hard"] += 1
            if soft:
                _ALIAS_STATS["soft"] += 1
        out = {}
        if hard:
            out["alias"] = hard[:limit]
        if soft:
            out["alias_soft"] = soft[:limit]
        return out

    def _chan_fts(self, q: str, where: str, scope: str | None, scopes: list[str] | None,
                  params: list[Any], limit: int, policy: dict, t0: float) -> dict:
        """全文通道（FTS5 trigram 子串/型号精确）+ 口头日子直查。

        两块原来都写在 search() 里，共 64 行：
          ① fts MATCH + scope 解域 + `fts_questions_weight` 两列 bm25；
          ② T-271 口头日子直查——问句带「12 月 5 号」这类写法时，日期字面命中的条排到 fts 通道最前
             （原因：拼进 OR 后被长正文的 bm25 压住，进不了前 150，等于没查）。

        `_w` 是本方法私有的 SQL 条件（旧的 title_exact / title_rare 两个通道曾错借这个变量，
        已在 T-289 / T-292 各自改成私有名，看 `docs/naming-map.md` 的「同名不同义」一节）。
        返回 `{"fts": [...]}` 或 `{}`，由调用方 `channels.update(...)` 合并。
        """
        _ids_fts: list[str] = []
        # 2026-12-10（S4-6）：这里原有「fts2 第二套词法」补招分支，已删。
        # 删的理由不是"不好用"，是**它从来没通过电**：迁移 14 在 2026-12-08 记了已应用
        # （oplog migrate target=14），但 sqlite_master 里没有 fts2 表；于是这条分支
        # 每次查询抛 `no such table: fts2` 被 except 吞掉，纯死码。词法整体要换（S5），
        # 别先给一条死路通电。表与迁移的历史记录留在 db.py，不再被运行时碰。
        _w = where
        if scope or scopes:
            _w = _w.replace("scope = ?", "m.scope = ?").replace("scope IN (", "m.scope IN (")
        fq = None
        fq = fts_query(q)
        # T-271：口头日子补进 fts 查询（只加日期写法，不加别的词）
        _dv = oral_date_variants(q)
        if _dv:
            _extra = " OR ".join('"%s"' % v for v in _dv)
            fq = (_extra + " OR " + fq) if fq else _extra
        if fq:
            # 问句列加权（P2.16）：fts 若已升级为 (content, questions) 两列，
            # 可给 questions 列更高 bm25 权重——"这条记忆能被怎么问"比正文更容易命中口语查询。
            # 单列老库上传权重会报列数不符，自动回退 rank，行为与改造前一致。
            qs_w = float(policy.get("fts_questions_weight", 1.0) or 1.0)
            # 表和别名的替换要覆盖两种写法：单域 scope = ? / 白名单 scope IN (
            _w = where
            if scope or scopes:
                _w = _w.replace("scope = ?", "m.scope = ?").replace("scope IN (", "m.scope IN (")
            base_sql = (
                "SELECT m.id FROM fts JOIN memory m ON m.rowid = fts.rowid "
                f"WHERE fts MATCH ? AND {_w} "
            )
            try:
                if qs_w == 1.0:
                    rows = self.db.q(base_sql + "ORDER BY rank LIMIT ?", [fq] + params + [limit])
                else:
                    try:
                        rows = self.db.q(base_sql + "ORDER BY bm25(fts, 1.0, ?) LIMIT ?",
                                         [fq] + params + [qs_w, limit])
                    except Exception:
                        rows = self.db.q(base_sql + "ORDER BY rank LIMIT ?", [fq] + params + [limit])
                _ids_fts = [r['id'] for r in rows]
                if str(policy.get("debug.timing") or "") == "on":
                    log.warning("ch-mark fts %dms q=%s", int((time.time() - t0) * 1000), q[:14])
            except Exception as exc:
                log.warning("fts channel failed: %s", exc)

        # （fts2 补招分支已删，见本条前面注释）
        # --- 2026-12-07（T-271）：口头日子直查通道
        # 起因：问「12 月 5 号那天的日记」，fts 里那条正文是「2026 12 05 日记 …」，
        # 拼进 OR 后 bm25 被 4168 字的长正文压住，进不了前 150，等于没查。
        # 做法：日期字面命中（原文带 2026-12-05 或归一化后带 2026 12 05）的条目直接排到 fts 通道最前，
        # 只对问句里真说了日子的情况生效，别的问法一点不影响。
        if _dv:
            try:
                _ph = " OR ".join(["m.title LIKE ? OR m.content LIKE ?"] * len(_dv))
                # 2026-12-07（T-393）：原来是 _pp，跟上面「后处理回捞用的过滤参数」撞名——
                # 只要问句带日子（今天/昨天/12月5号），_pp 就会被这里覆盖成日期通配符，
                # 到 _chunk_parent_promote/_profile_prepend 那一层就成了"3 个问号配 11 个参数"，
                # 整条检索降级走 ro fallback（实测「今天花了多少钱」「12 月 5 号的日记」都中）。
                _dvp: list[Any] = []
                for _v in _dv:
                    _dvp += ["%" + _v + "%", "%" + _v + "%"]
                _rows_d = self.db.q(
                    "SELECT m.id FROM memory m WHERE (" + _ph + ") AND " + _w + " LIMIT 40",
                    _dvp + params,
                )
                _ids_d = [r["id"] for r in _rows_d]
                if _ids_d:
                    _seen_d = set(_ids_d)
                    _ids_fts = _ids_d + [i for i in _ids_fts if i not in _seen_d]
            except Exception as exc:
                log.warning("oral-date channel failed: %s", exc)
        return {"fts": _ids_fts} if _ids_fts else {}

    def _chan_like(self, q: str, where: str, params: list[Any], limit: int,
                   policy: dict, t0: float) -> dict:
        """模糊通道：切词后逐词 LIKE（trigram 对 2 字词建不了索引，这条是必要的补位）。

        从 search() 搬出 283 行，内部按顺序做四件事（全都不改语义）：
          ① 先把口语错字替换掉（备分→备份 / 打呼鲁 / 显村），再切词；补同义词、
             短问句二字窗口兜底（只留库里真 LIKE 得到的）、长词补头尾两字；
          ② 长词的「标题里有没有」用一条 MAX(title LIKE ?) 聚合替代 N 次全表扫（T-336）；
          ③ 计分权重：`like.rarity` 按 bg2 二元组 df 做 idf、`like.anchor_weight` 给型号/英文词
             加倍（两个开关默认 0，即与旧口径逐字一致）；
          ④ 取候选：二元组倒排（`like.index.enabled`）→ 新鲜度/变更行数/尾部新行三重判定，
             补齐标题候选；任何一步不可用就静默退回全表 LIKE，并把命中情况记进 `_like_stat`
             （idx / usable / used / fallback / fb_hit / fb_empty），供运维看这条通道到底走哪条路。

        返回 `{"like": [...]}` 或 `{}`。
        """
        _ids_like: list[str] = []
        # --- 模糊通道（trigram 只有 2 字以内的短词查不到，靠切词后逐词 LIKE 补）
        # 改造（2026-11-28）：原来拿 normalize(q) 整句做 LIKE '%整句%'，中文问句
        # 不可能在正文里原样出现 → 60 题里只有 4 题有返回、期望条 0 命中。
        # 改成 jieba 切词后逐词 OR，2 字实词也能捞（实测 60 题全有返回、14 题捞到期望条）。
        # 2026-12-07（T-283）：先纠正口语错字，再切词。
        # 实测问「备分策略」：切出来是 ['备分','策略']，「备分」全库一条都不中，
        # 「策略」把「Everything 索引策略」顶到第 1，真正的备份总纲排第 2。
        # 错字要**替换**不是补词（补了「备份」两条各中一个词，比分仍打平）。
        _QT_FIX = {"备分": "备份", "打呼鲁": "打呼噜", "显村": "显存"}
        _qt = q or ""
        for _a, _b in _QT_FIX.items():
            if _a in _qt:
                _qt = _qt.replace(_a, _b)
        _like_terms = segment_terms(_qt, minlen=2, stop=LIKE_STOP)
        # 2026-12-07（T-283）：补口语/错别字的同义词（见 QUERY_SYNONYMS 注释）。
        # 只往模糊通道的词表里加词：原词留着不动，加的词参与同样的命中/计分/倒排。
        try:
            _qn_syn = normalize(q)
            _syn_add = []
            for _k, _alts in QUERY_SYNONYMS.items():
                if _k and _k in _qn_syn:
                    for _a in _alts:
                        if _a not in _like_terms and _a not in _syn_add:
                            _syn_add.append(_a)
            if _syn_add:
                _like_terms = (_like_terms + _syn_add)[:14]
        except Exception as exc:  # noqa: BLE001
            log.warning("query synonym expansion failed: %s", exc)
        # 2026-12-07（T-284）：短问句里的生僻词被切词吞掉 → 字面通道整条空。
        # 起因：问「助手是谁」，segment_terms 返回 []（jieba 不认「助手」，拆成单字，
        # 全被 minlen=2 滤掉），这句只走了向量通道：向量把碎片条「现在我们想想办法让
        # 助手更聪明 更像人」排第 1（sim 0.72），真答案「助手是谁｜…核心人设」sim 0.42
        # 排到第 45，分只有 0.017。
        # 兜底：切词结果不足 2 个词时，把问句里的连续汉字切成二字窗口，**只留库里真能
        # LIKE 到的**（先计数，计数 0 直接丢），这样生僻名字也能进倒排和计分。
        if len(_like_terms) < 2:
            _bg = []
            for _run in re.findall(r"[\u4e00-\u9fff]{2,}", _qt or ""):
                for _i in range(len(_run) - 1):
                    _w2 = _run[_i:_i + 2]
                    if _w2 in _like_terms or _w2 in _bg:
                        continue
                    _bg.append(_w2)
            _bg_ok = []
            for _w2 in _bg[:10]:
                try:
                    # 同 T-285：只问「有没有」，LIMIT 1 命中就停，不数总数。
                    _c2 = self.db.q(
                        f"SELECT 1 AS c FROM memory m WHERE (m.title LIKE ? OR m.content LIKE ?) AND {where} LIMIT 1",
                        ["%" + _w2 + "%", "%" + _w2 + "%"] + params,
                    )
                    if _c2:
                        _bg_ok.append(_w2)
                except Exception:  # noqa: BLE001
                    continue
            if _bg_ok:
                _like_terms = (_like_terms + _bg_ok)[:12]
        # 2026-12-07（T-281）：切词会把口语短语粘成一个长词，长词在标题里当然搜不到。
        # 实测「千问通没通」被切成 ['千问通','没通']，而库里那条标题写的是「千问」，
        # 于是整个 like 通道一个都命中不了。这里对 3 字以上、且标题里一条都搜不到的
        # 长词补「头两字/尾两字」，让「千问通」也能命中「千问」。
        # 2026-12-07 二次收紧：不加「标题里没有」这个条件会误伤——「备份成功」这种
        # 正常组合词被拆成「备份/成功」洒出去，把「最近一次备份成功」那题的第 1 名顶掉。
        if _like_terms:
            _extra_terms = []
            _longs = [_t for _t in _like_terms if len(_t) >= 3]
            # 2026-12-07（T-336）：长词"标题里有没有"改成一条聚合查询问完。
            # 病灶：原来每个长词单独跑一条 SELECT ... LIMIT 1。命中的词几毫秒就停，
            # 可**不命中**的词必须扫完整张表（实测 80ms/次），一句里有两三个不命中的
            # 长词，就是两三次全表扫堆在 like 通道上。这是检索 700ms 里最冤的一块。
            # 改法：MAX(title LIKE ?) 一次聚合同一批长词，全表只扫一遍。
            # 结论不变（有没有命中），只是把 N 次扫描并成 1 次。
            _tflags: list[bool] = []
            if _longs:
                try:
                    _sel = ", ".join(
                        ["MAX(m.title LIKE ?) AS h%d" % _i for _i in range(len(_longs))])
                    _row = self.db.q(
                        f"SELECT {_sel} FROM memory m WHERE {where}",
                        ["%" + _t + "%" for _t in _longs] + params,
                    )
                    if _row:
                        _tflags = [bool(_row[0]["h%d" % _i]) for _i in range(len(_longs))]
                except Exception as exc:  # noqa: BLE001
                    log.warning("title probe batch failed, fallback to per-word: %s", exc)
                    _tflags = []
                if not _tflags:
                    # 兜底：聚合出错时才逐词探（老路，行为等价）
                    for _t in _longs:
                        try:
                            _tc = self.db.q(
                                f"SELECT 1 AS c FROM memory m WHERE (m.title LIKE ?) AND {where} LIMIT 1",
                                ["%" + _t + "%"] + params,
                            )
                            _tflags.append(bool(_tc))
                        except Exception:  # noqa: BLE001
                            _tflags.append(False)
                for _t, _tn in zip(_longs, _tflags):
                    if _tn:
                        continue
                    for _sub in (_t[:2], _t[-2:]):
                        if _sub not in _like_terms and _sub not in _extra_terms:
                            _extra_terms.append(_sub)
            if _extra_terms:
                _like_terms = (_like_terms + _extra_terms)[:12]
        if _like_terms:
            # 2026-12-07（T-281）：模糊通道原来只扫正文，标题里的词完全搜不到。
            # 为什么这是硬伤：FTS 是 trigram 分词，**2 字词它根本建不了索引**（「千问」「显卡」
            # 「端口」这类全是 2 字），而逐词 LIKE 又只查 content_norm——于是一个词只写在标题里时，
            # 两条路都走不通：问「千问通没通」，标题就是「别再说「千问只写不读」」的那条，
            # 前 5 名里根本没有它。
            # 改法：逐词 LIKE 同时扫 title，命中按 like.title_weight 计分（默认 0.8，1.0＝与正文同权）。
            _tw = 1.0
            try:
                _tw = float(policy.get("like.title_weight", 0.8))
            except Exception:
                _tw = 0.8
            _pat = " OR ".join(
                ["content_norm LIKE ?"] * len(_like_terms) + ["title LIKE ?"] * len(_like_terms))
            # 按命中词数降序：命中越多越相关，避免虚词把长条目堆在前面。
            # 2026-12-06（T-201）加稀有度加权：trigram 认不了 2 字词，「备份/恢复」
            # 这类恰恰是 by-seat 最值钱的词，可「命中几个词」只数个数、不看词的宽窄——
            # 「记忆库」命中 4520 条也算 1 分，「恢复演练」命中 3 条也算 1 分，
            # 于是越泛的条目越占便宜。改成 Σ hit × (1 + rarity×idf)，
            # idf = ln(1 + 活跃总数 / 该词命中条数)，rarity=0 时与旧口径逐字一致。
            # idf 直接从 bg2 倒排的 n 列取（2 字词正好一个二元组），不额外扫表。
            _rarity = 0.0
            try:
                _rarity = float(policy.get("like.rarity", 0.0) or 0.0)
            except Exception:
                _rarity = 0.0
            _weights = [1.0] * len(_like_terms)
            if _rarity > 0:
                _tot = 0
                try:
                    _wr = self.db.q("SELECT v FROM bg2_meta WHERE k='watermark'")
                    if _wr:
                        _tot = int(json.loads(_wr[0]["v"])[0])
                except Exception:
                    _tot = 0
                if _tot <= 0:
                    _tot = 10000
                for _i, _t in enumerate(_like_terms):
                    _tn = normalize(_t)
                    if len(_tn) != 2:
                        continue
                    try:
                        _r = self.db.q("SELECT n FROM bg2 WHERE bg = ?", [_tn])
                    except Exception:
                        _r = []
                    _d = int(_r[0]["n"]) if _r else 0
                    if _d > 0:
                        _weights[_i] = 1.0 + _rarity * min(math.log(1.0 + _tot / _d), 6.0)
            # S3-2026-12-10：型号/英文锚点加权（默认 0.0＝关闭，行为与改动前逐字一致）。
            # 伤的题：Q64「跑 Win11 那台机器是什么配置」——期望条标题里就是 `Win11 26300`，
            # 但「机器/配置」两个泛词各中一次，`Win11` 这个**全库少见**的词也只算一次，
            # 于是 NAS 硬件规格（两条泛词都中）压在上面，期望条掉到第 21 名。
            # 根因：稀有度（like.rarity）目前只对 2 字词生效（bg2 只有二元组，
            # 长词没有现成的 df 来源），英文/型号词一律按权重 1.0 计，跟「配置」等价。
            # 这里不新建 df 表（要额外写路径、额外失效面），只按"像型号/英文"这一条确定性
            # 特征加固定倍率：含拉丁字母或数字的词（Win11 / i5-12490F / Qwen-Image）视作锚点。
            try:
                _anchor_w = float(policy.get("like.anchor_weight", 0.0) or 0.0)
            except Exception:
                _anchor_w = 0.0
            if _anchor_w > 0.0:
                for _i, _t in enumerate(_like_terms):
                    if re.search(r"[A-Za-z0-9]", _t or ""):
                        _weights[_i] = _weights[_i] * _anchor_w
            _hit_expr = " + ".join(
                ["(content_norm LIKE ?) * %.4f" % w for w in _weights]
                + ["(title LIKE ?) * %.4f" % (w * _tw) for w in _weights]
            )
            _vals = ["%" + normalize(t) + "%" for t in _like_terms]
            like_rows = None
            # 2026-12-05（W3 B-155）：二元组倒排先把候选缩到几百行，再跑**同一条 SQL**。
            # 只多一个 rowid IN (候选)，SELECT / WHERE / ORDER BY 一字不改，
            # 所以命中集合、命中词数、排序、并列顺序与改造前完全一致
            # （生产库 80 条真实查询实测 80/80 一致，速度 303ms -> 103ms）。
            # 索引缺失、过期（水印不一致）或候选过大时静默回退全表 LIKE，行为不变。
            if _truthy(policy.get("like.index.enabled", False)):
                # S1-2026-12-10：`_ok` 原来只在 churn 分支里赋值，索引新鲜或
                # mode=vector（不跑 like 通道）时未定义，传到 finalize 直接
                # UnboundLocalError（HTTP 500）。默认可用，只有 churn 检查能降级。
                _like_idx_usable = True
                try:
                    from . import bgindex as _bg
                    # W3-2026-12-05：这两步原来是 with self.db.lock 里用主连接做的，
                    # 一是串行化所有 like 通道，二是主连接挂事务时会读到旧 meta，
                    # 误判"索引新鲜"而用旧候选（漏掉刚写入的记忆）。改成只读连接。
                    try:
                        _rc = self.db._ro_conn()
                    except Exception:
                        _rc = self.db.conn
                    _age = int(policy.get("like.index.max_age_s", 900) or 900)
                    _fresh = _bg.is_fresh(_rc, _age)
                    _cand = _bg.candidates(_rc, _like_terms) if _fresh else None
                    _like_stat("idx" if (_fresh and _cand) else ("cand_none" if _fresh else "stale"))
                    if not _fresh:
                        # W3-2026-12-05（B-165 轻量版）：写完记忆水印必然变，但通常
                        # 只是尾巴多了几行。老行没动过就仍用旧索引，再把新行并进
                        # 候选 —— 集合完备、速度不掉，不用整题退回全表 LIKE。
                        # W3-2026-12-05（B-175）：老行没动过就不该因为「索引放了 15 分钟」
                        # 退回全表。可用性靠水印 + updated_at 判定，不靠挂钟；
                        # 长龄阈值单独一个开关，挂钟只用来兜底防无限陈旧。
                        try:
                            _hard = int(float(policy.get("like.index.max_age_hard", 604800) or 604800))
                        except Exception:
                            _hard = 604800
                        try:
                            _ccap = int(float(policy.get("like.index.churn_max", 300) or 300))
                        except Exception:
                            _ccap = 300
                        # W3-2026-12-05（B-208）：is_usable 要求老行 updated_at 完全没变，
                        # 实测改 1 条就把整条 like 通道打成全表 LIKE（fallback 4→106）。
                        # 改成"变更行数 <= churn_max 仍可用"，把变更行并进候选（超集，SQL 重新验词）。
                        _like_idx_usable, _old_max, _old_upd, _chg = _bg.is_usable_churn(_rc, _hard, _ccap)
                        if _like_idx_usable:
                            _c = _bg.candidates(_rc, _like_terms)
                            if _c is not None:
                                try:
                                    _tcap = int(float(policy.get("like.index.tail_max", 2000) or 2000))
                                except Exception:
                                    _tcap = 2000
                                _tail = _bg.new_rows(_rc, _old_max, _tcap)
                                if len(_tail) + len(_chg) <= _tcap:
                                    _cand = sorted(set(_c) | set(_tail) | set(_chg))
                                    _like_stat("usable")
                    if not _cand:
                        # 2026-12-07（T-284）：候选集空必须退回全表 LIKE，不能静默空转。
                        # 起因：问「助手是谁」，二元组倒排对「助手」给不出候选（_c=None），
                        # 日志只写 stale=1 used=0 fallback=0——既不报错也不退全表，
                        # 整句就只剩向量通道，答案条排到第 45 名。
                        like_rows = None
                    if _cand:
                        _like_stat("used")
                        # 2026-12-07（T-281）：二元组倒排只从正文建的，标题里才有的词
                        # （「千问」「只读端口」）会被候选集直接筛掉，后面 SQL 再对也没用。
                        # 这里补一次标题扫描把候选补齐——1500 来行的标题 LIKE 很便宜。
                        # 2026-12-07（T-336）：补上 LIMIT。这条扫描没有排序，LIMIT 能让
                        # SQLite 凑够行就停；不加上限时标题里常见的词（「记忆库」这类）
                        # 会把几千个 rowid 全捞出来再在 Python 里做集合差，白付一遍传输。
                        # 3000 行远高于正常补齐量（候选集本身上限 8000），漏不掉。
                        try:
                            _tph = " OR ".join(["title LIKE ?"] * len(_like_terms))
                            _trows = self.db.q(
                                f"SELECT rowid AS rid FROM memory WHERE ({_tph}) AND {where} LIMIT 3000",
                                _vals + params,
                            )
                            _extra = [r["rid"] for r in _trows if r["rid"] not in set(_cand)]
                            if _extra:
                                _cand = sorted(set(_cand) | set(_extra))
                        except Exception as _te:  # noqa: BLE001
                            log.warning("title-cand failed: %s", _te)
                        _ph = ",".join("?" * len(_cand))
                        like_rows = self.db.q(
                            f"SELECT id FROM memory WHERE rowid IN ({_ph}) AND {where} AND ({_pat}) "
                            f"ORDER BY ({_hit_expr}) DESC, importance DESC, rowid DESC LIMIT ?",
                            _cand + params + _vals + _vals + _vals + _vals + [limit],
                        )
                except Exception as exc:
                    log.warning("like index unavailable, fallback to full scan: %s", exc)
                    like_rows = None
            if like_rows is None:
                _like_stat("fallback")
                like_rows = self.db.q(
                    f"SELECT id FROM memory WHERE {where} AND ({_pat}) "
                    f"ORDER BY ({_hit_expr}) DESC, importance DESC, rowid DESC LIMIT ?",
                    params + _vals + _vals + _vals + _vals + [limit],
                )
                # 2026-12-07（T-285）：退回全表到底捞着没有。全表扫是这条通道最贵的一步，
                # 如果绝大多数退回都是空手而归，就说明候选集为空时其实"确实没有"，值得改成
                # 先探一条再决定扫不扫。
                _like_stat("fb_hit" if like_rows else "fb_empty")
        else:
            like_rows = self.db.q(
                f"SELECT id FROM memory WHERE {where} AND content_norm LIKE ? "
                "ORDER BY importance DESC, rowid DESC LIMIT ?",
                params + ["%" + normalize(q) + "%", limit],
            )
        if like_rows:
            _ids_like = [r["id"] for r in like_rows]
            if str(policy.get("debug.timing") or "") == "on":
                log.warning("ch-mark like %dms q=%s", int((time.time() - t0) * 1000), q[:14])
        return {"like": _ids_like} if _ids_like else {}

    def _chan_title_x(self, q: str, tx_w: float, where: str, scope: str | None,
                       scopes: list[str] | None, params: list[Any]) -> dict:
        """整条标题原样问的直查通道（T-282）。

        起因：抽查 120 条在库记忆、拿每条自己的标题当问句去查，R@1 只有 58.3%，一半连前 10 都进不去。
        主因是候选被截断——「记忆库」「台账」这种高频词命中上千行，like 通道按命中数和重要度截前 150，
        低重要度的老台账条在候选阶段就被丢掉。
        做法：问句 ≥6 字时另开一条通道，标题等于或包含整句问句的条直接进候选，
        按「完全相等 > 包含」再按重要度排，交给 RRF 投票；太短的问句不开，避免炸。

        权重 `tx_w` 由调用方计算并保留在本地（评分阶段 `w *= tx_w` 还要用它），
        这里只负责「权重>0 且问句够长时查一把」。T-289 的老坑：这里曾错借 fts 分支的 `_w`，
        问句切不出词时整条通道 NameError 被吞掉、静默失效；现在条件自己算，不再借任何人的变量。
        """
        _ids_titlex: list[str] = []
        # --- 2026-12-07（T-282）：整条标题原样问的直查通道
        # 起因：抽查 120 条在库记忆、拿每条自己的标题当问句去查，R@1 只有 58.3%，
        # 而且一半是「连前 10 都进不去」。翻明细发现主因是候选集被截断——「记忆库」
        # 「台账」这种高频词命中上千行，LIKE 通道按命中数和重要度截前 150，
        # 低重要度的老台账条在候选阶段就被丢掉，后面标题对不对根本没机会算。
        # 做法：问句 ≥6 字时另开一条通道，标题原样等于或包含整句问句的条直接进候选，
        # 按「完全相等 > 包含」再按重要度排，交给 RRF 投票。太短的问句不开，避免炸。
        # 权重由调用方算出并保留（评分阶段 `w *= _tx_w` 还要用），这里只接过来判断开不开。
        _tx_w = tx_w
        _qn = (normalize(q) or "").strip()
        if _tx_w > 0 and len(_qn) >= 6:
            # 2026-12-07（T-289）：这里原先借用 fts 分支里定义的 _w，而 _w 只在
            # `if fq:`（问句能切出检索词）里赋值。问句切不出词时（纯符号、纯停用词、
            # 太短），这条通道会抛 NameError 被 except 吞掉，日志只留一句
            # "title exact channel failed: cannot access local variable '_w'"，
            # 通道静默失效——而「标题原样问」恰恰是这条通道存在的理由。
            # 自己算一份别名改好的条件，不再依赖别的分支。
            _tx_where = where
            if scope or scopes:
                _tx_where = _tx_where.replace("scope = ?", "m.scope = ?").replace("scope IN (", "m.scope IN (")
            try:
                tx_rows = self.db.q(
                    f"SELECT m.id, m.title FROM memory m "
                    f"WHERE (m.title = ? OR m.title LIKE ?) AND {_tx_where} "
                    f"ORDER BY (m.title = ?) DESC, m.importance DESC LIMIT 20",
                    [q, "%" + q + "%", q] + params,
                )
                if tx_rows:
                    _ids_titlex = [r["id"] for r in tx_rows]
            except Exception as exc:  # noqa: BLE001
                log.warning("title exact channel failed: %s", exc)
        return {"title_x": _ids_titlex} if _ids_titlex else {}

    def _chan_term(self, q: str, where: str, params: list[Any], limit: int,
                   policy: dict, mode: str) -> dict:
        """英文标识符直查通道（W1-#051）。

        只认英文标识符（nightly_grow / personas.json / ComfyUI 这类），且只在「全库命中条数落在
        [1, term.max_hits]」时启用——命中太多的（nas/dsh/excel 几百条）没有区分度，宁可不加。
        排序口径与 like 一致：先按命中几个标识符，再按 importance；每个标识符贡献 1/命中条数
        （第一版按「命中几个」排，实测被 wide 词压死：persona-growth 全库 ~30 条，nightly_grow 只有 8 条）。
        同分兜底用 rowid 不用 mem_id（mem_id 是随机 uuid，重建库后同分的两条顺序会翻）。

        这是加法通道：查询里没有标识符时整段跳过，零开销、零影响。
        """
        _ids_term: list[str] = []
        # --- 标识符直查通道（2026-12-04 / W1-#051，独立通道）
        # 只认英文标识符（nightly_grow / personas.json / ComfyUI 这类），
        # 且只在"全库命中条数落在 [1, term.max_hits]"时启用 —— 命中太多的
        # （nas/dsh/excel 几百条）没有区分度，宁可不加。
        # 排序口径与 like 一致：先按命中几个标识符，再按 importance。
        # 这是加法通道：查询里没有标识符时整段跳过，零开销、零影响。
        if _truthy(policy.get("term.enabled", True)) and mode in ("hybrid", "keyword"):
            _tc = ident_terms(q)
            if _tc:
                _tmax = int(policy.get("term.max_hits", 40) or 40)
                # 一次查询同时判断区分度并取候选：取 tmax+1 条，
                # 超过 tmax 就说明这个词太常见（nas/dsh/excel），整词丢弃。
                # 语义与"先 count 再取"完全等价，但查询数减半、且 LIMIT 能提前终止扫描。
                _bags: dict[str, list[tuple[str, int]]] = {}
                for _t in _tc:
                    _rs = self.db.q(
                        f"SELECT id, rowid AS rid FROM memory WHERE {where} AND content_norm LIKE ? "
                        "ORDER BY importance DESC, rowid DESC LIMIT ?",
                        params + ["%" + normalize(_t) + "%", _tmax + 1],
                    )
                    if 0 < len(_rs) <= _tmax:
                        _bags[_t] = [(r["id"], int(r["rid"])) for r in _rs]
                if _bags:
                    # 按稀有度加权：每个标识符贡献 1/命中条数。
                    # 第一版按"命中几个标识符"排序，实测被 wide 词压死——
                    # persona-growth 全库 ~30 条，nightly_grow 只有 8 条，
                    # 混排后 8 条稀有命中全被挤出名额。稀有才是这类词的价值。
                    _per = int(policy.get("term.per_rows", 8) or 8)
                    _seen: dict[str, tuple[float, int]] = {}
                    for _t, _rows_t in _bags.items():
                        # 2026-12-07（T-292）：这个变量原来叫 _w，和 fts 分支里的
                        # SQL 条件 _w 同名，跑过一次就把 _w 变成浮点，后面任何借用
                        # _w 的通道（标题稀词）都会拼出 "AND 0.25"。改名止损。
                        _tw = 1.0 / max(1, len(_rows_t))
                        for _mid, _rid in _rows_t[:_per]:
                            _old = _seen.get(_mid)
                            _new_score = (_old[0] if _old else 0.0) + _tw
                            _seen[_mid] = (_new_score, _rid if _old is None else min(_rid, _old[1]))
                    if _seen:
                        _mrows = min(limit, int(policy.get("term.max_rows", 12) or 12))
                        # 2026-12-12（第 50 层）：兜底从 mem_id 换成 rowid。
                        # 理由：mem_id 是随机 uuid，同一份语料重建库后 id 全变，
                        # 同分的两条顺序跟着翻（`search_cmp` 新版自比都过不了，
                        # 只能靠"旧版自比也抖"来解释）。rowid 在同一份语料上是
                        # 插入顺序，重建后不变 —— 生产顺序不变，测试才可比。
                        _ids_term = sorted(
                            _seen, key=lambda m: (-_seen[m][0], _seen[m][1])
                        )[:_mrows]
        return {"term": _ids_term} if _ids_term else {}

    def _chan_exp(self, q: str, where: str, params: list[Any], limit: int,
                  policy: dict) -> dict:
        """同义扩展通道（独立通道、低权重）：把「密码管理器 / Keepass」「备份 / 同步」对上。

        扩出来的词只在这里查一把，按正文长度升序取（短条更像答案），限量 `expand.max_rows`。
        命中的 id 由调用方一并记成 `expanded_ids`，评分阶段对「扩出来的条」另有一档处置。
        """
        _ids_exp: list[str] = []
        # --- 同义扩展通道（独立通道、低权重）：把"密码管理器/Keepass""备份/同步"对上
        if _truthy(policy.get("expand.enabled", True)):
            xp = qexpand.expand_synonyms(
                q, str(self.s.data_dir),
                int(policy.get("expand.max_tokens", 12) or 12),
                int(policy.get("expand.per_group", 3) or 3),
            )
            if xp:
                exp_limit = min(limit, int(policy.get("expand.max_rows", 8) or 8))
                pattern = " OR ".join(["content_norm LIKE ?"] * len(xp))
                xp_rows = self.db.q(
                    f"SELECT id FROM memory WHERE {where} AND ({pattern}) "
                    "ORDER BY length(content) ASC LIMIT ?",
                    params + ["%" + normalize(t) + "%" for t in xp] + [exp_limit],
                )
                if xp_rows:
                    _ids_exp = [r["id"] for r in xp_rows]
        return {"exp": _ids_exp} if _ids_exp else {}

    def _chan_chunk(self, q: str, qvec, direct_ids, limit: int, where: str,
                    params: list[Any], policy: dict[str, Any]) -> list[str]:
        """分块召回通道（P2.14，默认关）。

        背景：长文单向量被摊薄——实测 Q66 整段 sim 0.4840、按句切开最佳句 0.7248。
        这是业界"parent-document / small-to-big"的标准问题：小单元负责被找到，
        大单元负责被阅读。但直接采用"父条 sim 取 max(自身, 子块)"会零和：长父条
        排名抬升后挤掉短答案，实测 pass@3 49->47。所以做成独立低权重通道，只补
        「父条没被直接召回」的空缺，已经直接命中的父条一律不碰。

        返回 [] 表示"这次没有可补的父条"（调用方据此决定是否建通道键）。
        """
        _t3 = time.time()
        pool = self._vector_topk(qvec, max(limit, 300), where, params)
        pool_ids = [m for m, _ in pool]
        if not pool_ids:
            return []
        ph = ",".join("?" * len(pool_ids))
        pmap: dict[str, str] = {}
        for r in self.db.q(
            f"SELECT id, kind, meta FROM memory WHERE id IN ({ph})", pool_ids
        ):
            if r["kind"] != "doc_chunk":
                continue
            try:
                m = json.loads(r["meta"] or "{}")
            except Exception:
                continue
            pid = m.get("parent_id")
            if pid:
                pmap[r["id"]] = pid
        if not pmap:
            return []
        direct = set(direct_ids or ())
        best: dict[str, float] = {}
        for mid, sim in pool:
            pid = pmap.get(mid)
            if not pid or pid in direct:
                continue
            if float(sim) > best.get(pid, -1.0):
                best[pid] = float(sim)
        if not best:
            return []
        topn = max(1, int(policy.get("chunk_recall_top", 20) or 20))
        mine = [k for k, _ in sorted(best.items(), key=lambda x: (-x[1], x[0]))][:topn]
        if str(policy.get("debug.timing") or "") == "on":
            log.warning("vec-pool %dms q=%s", int((time.time() - _t3) * 1000), q[:14])
        return mine

    def _chan_opsd(self, q: str, policy: dict[str, Any], include_ops: bool,
                   scope: str | None, scopes: list | None) -> list[str]:
        """运维域直通通道（2026-12-06 T-198）。

        病灶：门判为真（问句确实是运维题）之后，ops:mnemo 的真经验在全局通道里仍进不来。
        实测「记忆库备份怎么恢复」：域内限域检索里「恢复演练怎么验备份能用」排第 1（0.194），
        全域却掉到第 16 名开外、0.05 分；前 8 全是 default 域的无关条。

        第一版实现（vector+fts+like 三路域内 RRF）实测失败：域内也有自己的高频噪声。
        所以这里只用一路：**域内字面 + 稀有度加权**。要求至少命中 2 个实词，
        单实词问句直接跳过，不许硬塞。policy.opsd_weight 设 0 即回到原行为。
        """
        _opsd_raw = policy.get("opsd_weight", None)
        _opsd_w = 1.6 if _opsd_raw is None else max(0.0, float(_opsd_raw or 0.0))
        if not (include_ops and _opsd_w > 0 and not (scope or scopes)):
            return []
        try:
            _ow = ("state IN ('active','cold') AND state != 'deleted' AND "
                   "(scope = 'ops' OR scope = 'mnemo' OR scope GLOB 'ops:*')")
            _oterms = segment_terms(q, minlen=2, stop=LIKE_STOP)
            if len(_oterms) < 2:
                return []
            _odf: dict[str, int] = {}
            for _t in _oterms:
                _odf[_t] = max(1, int(self.db.q1(
                    "SELECT count(*) c FROM memory WHERE " + _ow
                    + " AND content_norm LIKE ?", ["%" + normalize(_t) + "%"])["c"]))
            _opat = " OR ".join(["content_norm LIKE ?"] * len(_oterms))
            _ovals = ["%" + normalize(t) + "%" for t in _oterms]
            _osc: dict[str, tuple[float, float, int]] = {}
            for _r in self.db.q(
                    "SELECT id, rowid AS rid, kind, title, content_norm, importance FROM memory WHERE " + _ow
                    + " AND (" + _opat + ")", _ovals):
                # 运维流水/长文档块不进直通：CONFIG-LOCK 切片、台账 doc、status 状态条
                # 都同时含「记忆+备份+恢复」，但它们不是"遇到这事怎么办"的经验。
                if str(_r["kind"] or "") in ("doc", "doc_chunk", "event", "status", "diary"):
                    continue
                _cn = _r["content_norm"] or ""
                _ti = normalize(_r["title"] or "")
                _hits = 0
                _s2 = 0.0
                _sT = 0.0
                for _t in _oterms:
                    _nt = normalize(_t)
                    if _nt in _cn or _nt in _ti:
                        _hits += 1
                        _s2 += 1.0 / _odf[_t]
                        if _nt in _ti:
                            # 标题命中才是"这条讲的就是这件事"：2026-12-06 实测
                            # 70 条候选同分 0.0350（都含记忆+备份+恢复），只按 id
                            # 兜底等于随机，捞上来全是 CONFIG-LOCK 切片。
                            _sT += 1.0 / _odf[_t]
                if _hits >= 2:
                    _osc[_r["id"]] = (_s2 + 2.0 * _sT, float(_r["importance"] or 0.0), int(_r["rid"]))
            if not _osc:
                return []
            _nrow = max(1, int(policy.get("opsd_rows", 3) or 3))
            # 2026-12-12（第 50 层）：同分兜底也从 mem_id 换成 rowid，理由同 term 通道
            # （mem_id 是随机 uuid，重建库后同分组顺序会翻，测试无法自比）。
            return [
                m for m, _v in sorted(_osc.items(), key=lambda x: (-x[1][0], -x[1][1], x[1][2]))
            ][:_nrow]
        except Exception as exc:  # noqa: BLE001
            log.warning("opsd channel failed: %s", exc)
            return []

    def _chan_title_rare(self, q: str, where: str, params: list[Any],
                         scope: str | None, scopes: list | None,
                         policy: dict[str, Any], like_terms: list[str] | None) -> list[str]:
        """标题稀词通道（2026-12-07 T-281）。

        病症：问「千问通没通」这种短口语问句，第 1 名永远是「考卷不能进检索池」这类规矩条
        ——正文长、命中面广，fts 和 like 都排第 1；真正写着「千问」的那条，词只在标题里、
        正文没提，两个通道都排不上，只能靠向量吊在第 4。

        判据：问句里出现「只在极少数标题里出现」的词（≤ title_rare_df_max 条），就单独开
        一条通道，把标题含该词的条按命中词数排前面，交给 RRF 投票。规矩条该在"问规矩"
        时赢，不该在"问某个具体东西"时赢。
        """
        try:
            # 2026-12-07（T-292）：这里原先借用 fts 分支里的 _w。两个坑：
            # ① 问句切不出检索词（纯符号/停用词）时 _w 从未赋值 → NameError → 被 except 吞掉，
            #    日志只留 "title-rare channel failed"，通道静默失效；
            # ② 切得出词时，_w 在后面标识符通道里被赋成浮点权重（1/命中条数），
            #    拼进 SQL 就是 "AND 0.25"，同样报错。
            # 实测近 24 小时这条通道报警 8 次，一次也没真正生效过。自算一份条件。
            _rare_where = where
            if scope or scopes:
                _rare_where = _rare_where.replace("scope = ?", "m.scope = ?").replace("scope IN (", "m.scope IN (")
            _dfmax = int(policy.get("title_rare_df_max", 8) or 8)
            _rare: list[str] = []
            for _t in (like_terms or segment_terms(q, minlen=2, stop=LIKE_STOP)):
                if len(_t) < 2:
                    continue
                _cr = self.db.q(
                    f"SELECT count(*) AS c FROM memory m WHERE (m.title LIKE ?) AND {_rare_where}",
                    ["%" + _t + "%"] + params,
                )
                _n = int(_cr[0]["c"]) if _cr else 0
                if 0 < _n <= _dfmax:
                    _rare.append(_t)
            _rare = _rare[:6]
            if not _rare:
                return []
            _ph2 = " OR ".join(["m.title LIKE ?"] * len(_rare))
            _rrows = self.db.q(
                f"SELECT m.id, m.title, m.importance FROM memory m WHERE ({_ph2}) AND {_rare_where}",
                ["%" + _t + "%" for _t in _rare] + params,
            )
            _scored = []
            for _r in _rrows:
                _tt = _r["title"] or ""
                _cnt = sum(1 for _t in _rare if _t in _tt)
                _scored.append((_cnt, float(_r["importance"] or 0.0), _r["id"]))
            _scored.sort(reverse=True)
            return [x[2] for x in _scored][:20]
        except Exception as exc:
            log.warning("title-rare channel failed: %s", exc)
            return []

    def _chan_recent_important(self, q: str, policy: dict[str, Any], where: str,
                               params: list[Any], low_info_q: bool, t0: float) -> dict[str, list[str]]:
        """时近 / 推进语 / 重要度 三路通道（2026-12-12 从 search() 摘出，逻辑逐行未改）。

        为什么这三路放一起：它们是"不靠字面命中也无条件并入"的通道，毛病也同源
        （铁律/画像长条、分块、owner 区会在任何问句上占位），所以各自的闸门
        （scope != 'owner'、kind != 'doc_chunk'、channels.skip）本该并排看。
        共识门（channel_gate=consensus）不在这里：它要同时看 vector/fts/like，留在调用方。

        返回：{"recent": [...], "important": [...]} 必有（即使为空列表）；
        "cont" 只在真查到东西时出现——沿用原行为，空结果不占通道名。
        """
        # --- 时近 / 重要通道
        # 分块不进"时近/重要"通道：回填一次就给每篇长文生成十几条刚写入的高热度条目，
        # 会让 recent 通道变成"分块专区"，把真正的近期事实挤掉（实测 v1 21/24 → 23/24 的差就在这里）。
        # 2026-11-29：owner 区不进 recent（按写入时间）通道，理由同下面的 imp 通道。
        # 只挡 important 不够——实测「我用什么输入法」的第一名仍是「孩子：家人」，
        # 它走的是 recent：刚捞回 owner 区时 updated_at 变了，按时间排就排到最前。
        recent_gate = ""
        if not _truthy(policy.get("owner_in_recent", False)):
            recent_gate = " AND scope != 'owner'"
        _SKIP_CH = {x.strip() for x in str(policy.get("channels.skip") or "").split(",") if x.strip()}
        recent = [] if "recent" in _SKIP_CH else self.db.q(
            f"SELECT id FROM memory WHERE {where} AND kind != 'doc_chunk'{recent_gate} "
            "ORDER BY created_at DESC LIMIT ?",
            params + [20],
        )
        out: dict[str, list[str]] = {"recent": [r["id"] for r in recent]}
        # 2026-12-11：推进语直指「最近在办的事」。
        # 判据已经确认这类话（「按待办清单继续优化」）不含可检索信息——上一版只把它们
        # 的泛通道压下去，结果第 1 名从「pref 别名值」变成「跑题±4题是假波动」，还是不对。
        # 这类话真正想要的答案永远是"接着上次那件事"，所以直接给"最近的待办/计划"一条通道。
        # 只在 low_info_q 时开，正常问句一格都不影响。
        if low_info_q:
            try:
                cont = self.db.q(
                    f"SELECT id FROM memory WHERE {where} AND state='active' "
                    "AND (kind IN ('task','plan') OR title LIKE '%待办%' OR title LIKE '%计划%' "
                    "OR title LIKE '%清单%' OR title LIKE '%下一步%') "
                    "ORDER BY created_at DESC LIMIT ?",
                    params + [8],
                )
                if cont:
                    out["cont"] = [r["id"] for r in cont]
            except Exception as exc:  # 通道挂了不影响主检索
                log.warning("cont channel failed: %s", exc)
        if str(policy.get("debug.timing") or "") == "on":
            log.warning("ch-mark recent %dms q=%s", int((time.time() - t0) * 1000), q[:14])
        # 2026-11-29：owner 区（主人本人的事）不进"重要度"通道。
        # 起因：压力测试里问「我用什么输入法」，第一名是「孩子：家人」——它正文一个
        # "输入法"字都没有，字面也命不中，纯靠 importance 0.90 × owner 权重 1.15 蹭上榜。
        # 又拿 consensus 硬切试过，Q22/Q84 各掉一个第一名（pass@1 43→41），否决。
        # 结论：owner 条目该在被问到时靠语义/字面命中，不该无条件占位。
        # 用 policy.owner_in_important=true 可恢复旧行为。
        own_gate = ""
        if not _truthy(policy.get("owner_in_important", False)):
            own_gate = " AND scope != 'owner'"
        imp = [] if "important" in _SKIP_CH else self.db.q(
            f"SELECT id FROM memory WHERE {where} AND kind != 'doc_chunk'{own_gate} "
            "ORDER BY importance DESC, access_count DESC LIMIT ?",
            params + [20],
        )
        out["important"] = [r["id"] for r in imp]
        if str(policy.get("debug.timing") or "") == "on":
            log.warning("ch-mark important %dms q=%s", int((time.time() - t0) * 1000), q[:14])

        return out
