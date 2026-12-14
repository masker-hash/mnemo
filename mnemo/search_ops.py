"""检索一族：search 主流程 + 尾段（父条折叠/画像置顶/出口护栏/响应整形）。

S4（T-429 P2-3）：从 store.py 的 MemoryStore 迁出，mixin 方式挂回主类
（class MemoryStore(ShortMixin, SearchMixin)）。方法体一字未改（保留 4 空格缩进）。

**十一个通道键名对照（2026-12-11 补，别改名）**

`channels` 的键是"这一次检索从哪一路拿到了候选"。名字短是因为它们同时是
`chan_trace`/trace JSON/外部评测脚本输出里的键，**改名会让历史轨迹和跑分对不上账**，
所以宁可在这里列一张表：

| 键 | 含义 | 默认权重 |
| --- | --- | --- |
| `vector` | 向量近邻（onnx 中文模型，语义） | 1.0 + rrf_score_weight 加成 |
| `fts` | FTS5 trigram 全文（中文子串/型号精确） | 1.0 |
| `like` | SQL LIKE 兜底（2 字短词、trigram 够不着） | 1.0 |
| `recent` | 最近写入（抓"刚刚说过"） | 1.0 |
| `important` | 按 importance 排序（铁律/偏好）；口语短问降到 0.35 | 1.0 |
| `term` | 标识符直查（精确子串，比 like 强、比 vector 弱） | 0.9 |
| `title` | 标题**稀词**通道（只在标题里出现过的少见词） | `_trw` |
| `title_x` | 整条标题直查（标题整体命中问句） | `_tx_w` |
| `chunk` | 分块召回（长文按句切开找"最像的一句"，父条低权入口） | `chunk_recall_weight` |
| `exp` | 查询扩展补召回（同义词组）；只补空缺，不许压直接命中 | 0.45 |
| `opsd` | 运维域直通（命中运维词表才开，`_ops_gate_hit`） | `_opsd_w` |

其中 `term`/`title`/`title_x`/`opsd` 同时是"入口闸"的产物（问句不命中就不产生这个键），
所以读 `channels.get(...)` 时一定是 `or []`，不会报 KeyError。
"""
from __future__ import annotations

import json  # noqa: F401  显式声明（原靠 storekit 的 star import 带进来）
import time  # noqa: F401
from typing import Any  # noqa: F401

from .storekit import *  # noqa: F401,F403  与 store.py 共用同一套常量/工具函数
# 2026-12-11（S21c）：storekit 里新加的名字不一定会被 star import 带进来
# （实测 _rulev 分支上线后 /v1/search 直接 500: NameError RULE_INTENT_Q_RE），显式再导一次。
from .storekit import RULE_INTENT_Q_RE  # noqa: F401


# 2026-12-12（结构收口第一刀）：search 尾段的 23 个位置参数打包成 SearchCtx。
#
# 为什么：旧签名是 23 个裸位置参数（results, channels, policy, k, q, q_raw, scope, scopes,
# as_of, include_archived, include_raw, touch, trace, with_profile, client, typo_applied,
# expanded_ids, include_ops, prefetch_where, t0, _t_ch, params_promote, _id_topic），
# 调用点必须按顺序对齐 23 个变量；想加/挪一个就得同时数调用点与函数体——
# 这就是"改一处排序要心里同时装着 5 个文件"的具体来源。
#
# 这一刀**只搬形参，不碰逻辑**：函数体开头把字段解包回同名局部变量，后面一行不改，
# 返回类型仍是 list。要改行为是下一刀的事（分组、只读化、把 channels 与 trace 收成结构体）。
from dataclasses import dataclass, field
from types import SimpleNamespace


@dataclass
class SearchCtx:
    """_search_finalize 的入参容器。字段与旧位置参数一一对应；重排会静默错位，别动顺序。"""

    # 产物与通道
    results: list
    channels: dict
    policy: dict
    # 查询与条数
    k: int
    q: str
    q_raw: str
    scope: str | None
    scopes: list | None
    # 时间与可见性
    as_of: Any
    include_archived: bool
    include_raw: bool
    include_ops: bool
    # 行为开关
    touch: bool
    trace: dict
    with_profile: bool
    client: str | None
    typo_applied: Any
    # 中间产物
    expanded_ids: Any
    prefetch_where: str
    params_promote: Any
    _id_topic: str | None
    # 计时
    t0: float
    _t_ch: dict
    # 通道命中明细（2026-12-12 第 49 层新增，带默认值放在最后，不影响既有位置传参）
    chan_trace: dict = field(default_factory=dict)


from .search_chan import ChanMixin
from .search_score import ScoreMixin
from .search_tail import TailMixin
from .search_recall import RecallMixin
from .search_vec import VecMixin
from .search_row import RowMixin


class SearchMixin(ChanMixin, ScoreMixin, TailMixin, RecallMixin, VecMixin, RowMixin):
    def search(
        self,
        query: str,
        *,
        k: int = 8,
        scope: str | None = None,
        scopes: list[str] | None = None,
        kinds: list[str] | None = None,
        include_archived: bool = False,
        include_superseded: bool = False,
        mode: str = "hybrid",
        touch: bool = False,  # P0：读路径不写库，避免搜索把 last_access 刷新成"假热度"
        trace: bool = False,  # 2026-12-01：落召回轨迹，供 memory_feedback 护栏校验
        client: str = "",
        explain: bool = True,
        include_raw: bool = False,  # 2026-11-27（C03）：连 meta.raw（改写前原话）一起返回，默认关
        as_of: str | None = None,   # 2026-12-03：时间点回看（"那时候库里是什么"），空 = 只看现行
        with_profile: bool = False,  # 2026-12-04：结果最前面补一条档案直查（结构化事实）
        include_ext: bool | None = None,   # 2026-12-08 T-407：None=按问句自动判（_ext_want）；True/False 照旧显式控制
        include_ops: bool | None = None,  # 2026-12-05：None=按问句自动判（命中运维词表才放开 ops:*）
    ) -> dict[str, Any]:
        t0 = time.time()
        q = clip(query or "", 2000).strip()
        if not q:
            return {"query": q, "results": [], "note": "empty query", "took_ms": 0}
        policy = self.db.policy()
        chan_w = policy.get("channel_weights") or {}
        # 2026-12-11：推进语（「按待办清单继续优化」这类）几乎不携带检索信息，
        # 但字面全是高频词，会把三条通道一起带偏（实测：raw_echo 召回 3 条无关流水，
        # 向量通道对三种说法的前 3 名完全相同）。这里只改权重、不改名次计算：
        # 向量/模糊压到 0.35 与 0.5，字面抬到 1.4（实测字面能把「优化待办清单」顶到第 1）。
        low_info_q = is_continuation_query(q)
        if low_info_q:
            chan_w = dict(chan_w)
            chan_w["vector"] = float(chan_w.get("vector", 1.0)) * float(policy.get("lowinfo_vector_w", 0.35) or 0.35)
            chan_w["like"] = float(chan_w.get("like", 0.6)) * float(policy.get("lowinfo_like_w", 0.5) or 0.5)
            chan_w["fts"] = float(chan_w.get("fts", 0.95)) * float(policy.get("lowinfo_fts_w", 1.4) or 1.4)

        # --- 查询扩展（P1-7）：先纠错字，再把短专名换成全称，再用同义词补词面召回
        q_raw = q
        typo_applied: list[str] = []
        expanded_ids: set[str] = set()
        if _truthy(policy.get("expand.enabled", True)):
            fixed, typo_applied = qexpand.fix_typos(q, str(self.s.data_dir))
            # 2026-11-28：短专名归一（SU→SketchUp 这类）。放在整句这一层，
            # 是因为三条通道（向量/字面/模糊）读的都是这个 q，替换一次三路都受益。
            fixed2, alias_applied = qexpand.fix_aliases(fixed, str(self.s.data_dir))
            if alias_applied:
                typo_applied = list(typo_applied) + alias_applied
                fixed = fixed2
            # 2026-12-10（S9）：问法→主题词（"那台机器什么配置"补"硬件基线"）。
            # 只补窄条件下的一条规范词，不做同义扩写（S3-10 试过全局扩写，两极分化）。
            if _truthy(policy.get("query.rewrite", True)):
                fixed3, rw_applied = qexpand.rewrite_query(fixed, str(self.s.data_dir))
                if rw_applied:
                    typo_applied = list(typo_applied) + ["rw:" + x for x in rw_applied]
                    fixed = fixed3
            if fixed and fixed != q:
                q = fixed
        # 2026-11-24：通道候选数量改为可调（policy.channel_limit，回退 settings）。
        # 起因：扩到 60 题尺子后发现一批"语义正确但不够最高"的答案被硬挡在门外——
        # Q56/Q47/Q48 的期望条 sim 0.48~0.53，在全库 1339 条里排 136/158/200 名，
        # 而向量通道只取前 40，压根进不了融合。库里大量 event 流水账占着前排。
        limit = max(10, int(policy.get("channel_limit", self.s.channel_limit)))
        if include_ops is None:
            include_ops = _ops_gate_hit(q, policy)
        # 2026-12-08（T-407）：外挂笔记按问句自动放开。None 才自动，显式 true/false 照旧。
        if include_ext is None:
            include_ext = _ext_want(q, policy)
            # 2026-12-11（R5）：词表没命中，但问句就是某篇外挂笔记的标题 —— 也放开。
            # 只加这一个条件，词表本身的判断不变（正常聊天照样排除 ext）。
            if not include_ext and self._ext_title_hit(q):
                include_ext = True
        _ops_plain = _truthy(policy.get("ops_gate_plain", 1))
        where, params = self._where(
            scope=scope, scopes=scopes, kinds=kinds, include_archived=include_archived,
            include_superseded=include_superseded, as_of=as_of, include_ext=include_ext,
            include_ops=bool(include_ops), ops_plain=_ops_plain
        )
        # 后处理（画像置顶、分块父条）回捞源条时用的过滤：仍旧只管 state + 可见域，
        # 不继承 include_superseded / include_archived —— 那两条是给检索通道用的，
        # 历史行为是"源条只要没删就允许被顶上来"，这里保持原样，只补一条 scope。
        # 2026-12-11（R1）：名字从 _pw/_pp 改成 where_promote/params_promote。
        # `_pp` 历史上被 T-393 撞过一次名（日期通配符覆盖了这里的参数，整条检索降级），
        # 短变量名在这段 2600 行的函数里迟早再撞一次。
        where_promote, params_promote = self._where(scope=scope, scopes=scopes, include_archived=True,
                                                    include_superseded=True, include_ext=include_ext,
                                                    include_ops=bool(include_ops), ops_plain=_ops_plain)
        prefetch_where = where_promote + " AND state IN ('active','cold')"
        channels: dict[str, list[str]] = {}
        sim_of: dict[str, float] = {}

        # --- 向量通道
        cw = float(policy.get("chunk_recall_weight", 0.0) or 0.0)
        if mode in ("hybrid", "vector"):
            try:
                _t0 = time.time()
                qvec = self.embedder.encode_one(q, is_query=True)
                _t1 = time.time()
                vec_hits = self._vector_topk(qvec, limit, where, params)
                _t2 = time.time()
                channels["vector"] = [mid for mid, _ in vec_hits]
                if str(policy.get("debug.timing") or "") == "on":
                    log.warning("vec-enc %dms q=%s", int((_t1 - _t0) * 1000), q[:14])
                    log.warning("vec-knn %dms q=%s", int((_t2 - _t1) * 1000), q[:14])
                if str(policy.get("debug.timing") or "") == "on":
                    log.warning("ch-mark vector %dms q=%s", int((time.time() - t0) * 1000), q[:14])
                sim_of = {mid: float(sim) for mid, sim in vec_hits}
                # --- 分块召回通道（P2.14，默认关）
                # 背景：长文单向量被摊薄——实测 Q66 整段 sim 0.4840、按句切开最佳句 0.7248。
                # 这是业界"parent-document / small-to-big"的标准问题：小单元负责被找到，
                # 大单元负责被阅读。
                # 但直接采用"父条 sim 取 max(自身, 子块)"会零和：长父条排名抬升后
                # 挤掉短答案，实测 pass@3 49->47。所以这里做成独立低权重通道，
                # 只补「父条没被直接召回」的空缺，已经直接命中的父条一律不碰。
                if cw > 0:
                    _ids_chunk = self._chan_chunk(q, qvec, channels["vector"], limit, where, params, policy)
                    if _ids_chunk:
                        channels["chunk"] = _ids_chunk
            except Exception as exc:
                log.warning("vector channel failed: %s", exc)
        # --- 全文通道
        if mode in ("hybrid", "keyword"):
            # 2026-12-13（0.6.61）：先走「声明式问法」通道——它比 fts 更硬，索引里存的是
            # 记忆自己写的原句，不经过 jieba 切词。见 search_chan._chan_alias 的说明。
            channels.update(self._chan_alias(q, where, params, scope, scopes, limit, policy))
            channels.update(self._chan_fts(q, where, scope, scopes, params, limit, policy, t0))
            channels.update(self._chan_like(q, where, params, limit, policy, t0))
            _tx_w = float(policy.get("title_exact_channel", 1.0) or 0.0)
            channels.update(self._chan_title_x(q, _tx_w, where, scope, scopes, params))
            channels.update(self._chan_term(q, where, params, limit, policy, mode))
            _exp = self._chan_exp(q, where, params, limit, policy)
            if _exp:
                channels.update(_exp)
                expanded_ids = set(_exp["exp"])
        # --- 时近 / 推进语 / 重要度通道（2026-12-12 摘成 _chan_recent_important，逻辑未改）
        channels.update(self._chan_recent_important(q, policy, where, params, low_info_q, t0))

        # --- 通道共识门（P0 调优项）：recent/important 天生"无条件并入"，
        #     会让铁律/画像长条在任何查询上都占位。consensus 模式只保留
        #     同时被语义通道（vector/fts/like）命中的条目，其余退回纯加权。
        if policy.get("channel_gate") == "consensus":
            sem = set(channels.get("vector") or []) | set(channels.get("fts") or []) | set(channels.get("like") or [])
            for name in ("recent", "important"):
                if name in channels:
                    kept = [m for m in channels[name] if m in sem]
                    if kept:
                        channels[name] = kept
                    else:
                        channels.pop(name, None)

        # --- 2026-12-06（T-198）运维域直通（opsd，policy.opsd_weight 默认 1.6）
        # 病灶：门判为真（问句确实是运维题）之后，ops:mnemo 的真经验在全局通道里仍进不来。
        # 实测「记忆库备份怎么恢复」：域内限域检索里「恢复演练怎么验备份能用」排第 1（0.194），
        # 全域却掉到第 16 名开外、0.05 分；前 8 全是 default 域的无关条，第 1 名还是
        # 画像置顶塞进来的 sim=0 事件条。另外两条备份经验条连 fused 都进不去
        # （vector 第 45 名之后、like 通道 150 条被「命中词数」排序截断）。
        # 结论：不是没知识，也不是门没开，是两条 150 上限的通道把 ops 条挡在融合之外。
        #
        # 第一版实现（vector+fts+like 三路域内 RRF）实测失败：域内也有自己的高频噪声。
        # 「记忆备份」「怎么恢复」这两个假词把「探针断言机制」顶到第 1（0.425），
        # 域内向量前 5 名也全是别的运维条（sim 0.74 的都不沾备份），三条真经验条
        # 只出现在域内 like 的第 4、6 名 —— 三路 RRF 反而让噪声互相抬轿子。
        # 所以这里只用一路：**域内字面 + 稀有度加权**。理由：运维问句的实词
        # （备份/恢复/端口/去重/问号）在这类经验条里几乎必然出现，而域内向量被
        # 「记忆库」这种高频主题带偏；稀有度（1/域内文档数）保证「恢复」(46 条)
        # 压过「记忆」(204 条)。要求至少命中 2 个实词，单实词问句直接跳过，不许硬塞。
        #
        # 全域排名逻辑一行没动，域外条目一条不加，ops 帽子（2 条）照旧生效；
        # policy.opsd_weight 设 0 即回到原行为。
        # 2026-12-06：0 必须真的等于关。写成 `policy.get(k, 1.6) or 1.6` 时 0 会被 or 吞掉
        # （当轮扫参实测：设 0 照样按 1.6 跑，等于关不掉）。
        _opsd_raw = policy.get("opsd_weight", None)
        _opsd_w = 1.6 if _opsd_raw is None else max(0.0, float(_opsd_raw or 0.0))
        if include_ops and _opsd_w > 0 and not (scope or scopes):
            _ids_opsd = self._chan_opsd(q, policy, include_ops, scope, scopes)
            if _ids_opsd:
                channels["opsd"] = _ids_opsd

        # --- RRF 融合
        # --- 2026-12-07（T-281）：标题稀词通道
        # 病症：问「千问通没通」这种短口语问句，第 1 名永远是「考卷不能进检索池」这类规矩条
        # ——正文长、命中面广，fts 和 like 都排第 1；真正写着「千问」的那条（mem_63496b…），
        # 词只在标题里、正文没提，两个通道都排不上，只能靠向量吊在第 4。
        # 判据：问句里出现「只在极少数标题里出现」的词（≤ title_rare_df_max 条），
        # 就单独开一条通道，把标题含该词的条按命中词数排前面，交给 RRF 投票。
        # 规矩条该在「问规矩」时赢，不该在「问某个具体东西」时赢。
        _trw = float(policy.get("title_rare_boost", 1.0) or 0.0)
        if _trw > 0:
            # 2026-12-13（0.6.21）：这里原来传的是 `_like_terms`，那是**在下面 like 通道里才算出来的局部
            # 变量**（本函数 L558 一带），此处尚未定义 → 只要把 title_rare_boost 打开就 NameError，
            # 整个 /v1/search 500。线上一直把这键关在 0，所以两年没人发现；开源用户一打开就崩。
            # 传 None 是函数自己支持的路子：`_chan_title_rare` 里 `like_terms or segment_terms(q, ...)`。
            _ids_title = self._chan_title_rare(q, where, params, scope, scopes, policy, None)
            if _ids_title:
                channels["title"] = _ids_title
        rk = float(policy.get("rrf_k") or self.s.rrf_k)        # P2.8 加权 RRF（默认关，rrf_score_weight=0 时行为与旧版完全一致）。
        # 起因：RRF 只看名次，w/(rk+rank)，会把"sim 0.6409 对 0.49"这种强信号
        # 压成"第1名对第2名"的固定差（1/9 对 1/10）。实测向量通道背景 sim 挤在
        # 0.37~0.41、正确条能到 0.45~0.64，这份置信度在融合时被完全丢掉，
        # 于是更强的那条反而被别的通道用名次顶掉。这里按通道内 min-max 归一化
        # 的相对置信度给 vector 通道加权，把强度带回融合层。
        alpha = float(policy.get("rrf_score_weight", 0.0) or 0.0)
        rel_of: dict[str, float] = {}
        if alpha > 0 and sim_of:
            vals = [float(v) for v in sim_of.values()]
            lo, hi = min(vals), max(vals)
            span = (hi - lo) or 1.0
            rel_of = {mid: (float(v) - lo) / span for mid, v in sim_of.items()}
        fused: dict[str, float] = {}
        chan_trace: dict[str, dict[str, int]] = {}
        for name, ids in channels.items():
            w = float(chan_w.get(name, 1.0))
            # 2026-11-30：日常口语短问不参与「重要度」通道。
            # 规则条 importance=1.0，在这条通道里稳居前列，一问「吃了没」就把
            # 规则条顶到第 1；而短口语问句要的是生活内容，重要条帮不上忙。
            # 长问句、专业问句照旧走全部通道，尺子不受影响。
            if name == "important" and is_casual_query(q):
                w *= float(policy.get("important_casual_weight", 0.35) or 0.35)
            if name == "exp":
                # 扩展通道只做"补召回"，不许爬到直接命中头上
                w *= float(policy.get("expand.weight", 0.45))
            if name == "cont":
                # 推进语专用的「最近待办」通道（只在 is_continuation_query 时才有）
                w *= float(policy.get("lowinfo_cont_w", 1.3) or 1.3)
            if name == "term":
                # 标识符直查：精确子串命中，比 like 强、比 vector 略弱（默认 0.9）。
                # 不给满权的原因：它只看字面包含，同一条文档里同一个标识符出现多次
                # 也只算 1 次命中，语义强度有限。
                w *= float(policy.get("term.weight", 0.9) or 0.9)
            if name == "chunk":
                # 分块召回同理：给父条一个低权重入口，不允许压过直接命中
                w *= cw
            if name == "opsd":
                # 2026-12-06（T-198）：运维域直通通道的权重，默认 1.0；设 0 等于关闭
                w *= _opsd_w
            if name == "title":
                # 2026-12-07（T-281）：标题稀词通道权重（policy 可调，默认 1.0）
                w *= _trw
            if name == "title_x":
                # 2026-12-07（T-282）：整条标题直查通道权重
                w *= _tx_w
            for rank, mid in enumerate(ids, start=1):
                factor = 1.0
                if alpha > 0 and name == "vector":
                    factor = 1.0 + alpha * rel_of.get(mid, 0.0)
                fused[mid] = fused.get(mid, 0.0) + w / (rk + rank) * factor
                chan_trace.setdefault(mid, {})[name] = rank

        # --- 图上扩散（联想）：限幅版，细节见 _graph_expand 的 docstring
        self._graph_expand(fused, chan_trace, policy)

        # --- 2026-12-13（0.6.61）：声明式问法硬命中 → 融合分设下限。
        # 为什么不用"加大通道权重"：融合分是所有通道之和，一条被多个通道命中的条目
        # 能堆到 0.8 以上（实测「我身高体重多少」第 1 名 0.86），而单通道第 1 名只有
        # 权重 1/(5+1)=0.167。想把声明命中的条稳在前 1，权重得开到 5~6，那就变成
        # "一条通道顶五条"，别的题会被它带偏。
        # 改成设下限：命中即令 fused ≥ alias.floor（默认 1.2，高于任何通道组合能到的水平）。
        # 语义上说得通——用户问的话正是这条记忆自己写的入口，这不是"像"，是"对"。
        _af = float(policy.get("alias.floor", 1.2) or 0.0)
        if _af > 0 and channels.get("alias"):
            for _mid in channels["alias"]:
                if _mid in fused and fused[_mid] < _af:
                    fused[_mid] = _af
                    chan_trace.setdefault(_mid, {})["alias"] = chan_trace.get(_mid, {}).get("alias", 1)

        if not fused:
            return {"query": q, "results": [], "channels": {k: len(v) for k, v in channels.items()}, "took_ms": int((time.time() - t0) * 1000)}

        _t_ch = time.time()  # T-429 埋点：通道路段结束时刻（policy debug.timing=on 才输出）
        # --- 取行 + 重排
        ids = list(fused.keys())
        rows = self._fetch_rows(ids, where, params)
        _sp = self._score_params(q, policy, channels)
        results = self._score_rows(rows, fused, sim_of, chan_trace, expanded_ids,
                                  q, policy, explain, _sp)
        # 2026-11-24：补确定性 tie-break。只按 score 排序时，分数相同的条目
        # 顺序取决于上游 _fetch_rows 的返回顺序（SQL IN 查询无 ORDER BY），
        # 同一查询两次可能互换名次（实测 Q29 在 1/2 之间漂）。加 id 作次级键。
        # --- 大模型重排：2026-12-13（0.6.50）整段删除
        # 原来这里对已召回候选再算一遍 1024 维大模型余弦，按 w/(rrf_k+rank) 加到原分上。
        # 实测从未执行：`MNEMO_LARGE` 从没开过，`self.large` 恒为 None，这段是死代码；
        # 配套的 `memory.embedding_large` 列（569 条 / 2.2 MB）也一并清了。
        # 留着这行注释是为了让后来人知道"曾经有过第二向量通道"，别又当新主意捡回来。

        # 2026-11-30：纯联想条目永远排在直接命中之后。
        # 起因：写入即召回自检里问「书房衣柜顶上那个显示器什么型号」，一条自己
        # 完全没命中的联想条（sim=0.0）被图扩散抬到天花板 0.4092，压过真正命中的
        # 那条（sim=0.668 / 0.3896）。根子在 graph_cap 用的是「最高分 × 0.55」，
        # 不是排名——当第 1 名和第 2 名挨得近，联想条就能越过去。
        # 语义上联想是「补召回」，不该盖过直接命中。
        # 已验证：尺子 29 道有效题，第一名没有任何一道是纯联想（graph_only 0），
        # 所以这条只影响联想条的位置，不影响分数。
        _LIVE_CH = {"vector", "fts", "like", "recent", "important", "exp", "chunk", "profile", "term"}

        def _graph_only(mid: str) -> bool:
            tr = chan_trace.get(mid) or {}
            if "graph" not in tr:
                return False
            return not (set(tr.keys()) & _LIVE_CH)

        results.sort(key=lambda x: (1 if _graph_only(x["id"]) else 0, -x["score"], x["id"]))
        # 先留宽一点：分块经常排在 k 名之后，若先砍到 k 再看分块，父条永远等不到提升
        results = results[: k * 3]
        return self._search_finalize(SearchCtx(
            results=results, channels=channels, policy=policy, k=k, q=q, q_raw=q_raw,
            scope=scope, scopes=scopes, as_of=as_of, include_archived=include_archived,
            include_raw=include_raw, touch=touch, trace=trace, with_profile=with_profile,
            client=client, typo_applied=typo_applied, expanded_ids=expanded_ids,
            include_ops=include_ops, prefetch_where=prefetch_where, params_promote=params_promote,
            _id_topic=_sp._id_topic, t0=t0, _t_ch=_t_ch, chan_trace=chan_trace,
        ))
