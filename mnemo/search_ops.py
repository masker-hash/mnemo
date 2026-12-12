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


class SearchMixin:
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
        where, params = self._where(
            scope=scope, scopes=scopes, kinds=kinds, include_archived=include_archived,
            include_superseded=include_superseded, as_of=as_of, include_ext=include_ext,
            include_ops=bool(include_ops)
        )
        # 后处理（画像置顶、分块父条）回捞源条时用的过滤：仍旧只管 state + 可见域，
        # 不继承 include_superseded / include_archived —— 那两条是给检索通道用的，
        # 历史行为是"源条只要没删就允许被顶上来"，这里保持原样，只补一条 scope。
        # 2026-12-11（R1）：名字从 _pw/_pp 改成 where_promote/params_promote。
        # `_pp` 历史上被 T-393 撞过一次名（日期通配符覆盖了这里的参数，整条检索降级），
        # 短变量名在这段 2600 行的函数里迟早再撞一次。
        where_promote, params_promote = self._where(scope=scope, scopes=scopes, include_archived=True,
                                                    include_superseded=True, include_ext=include_ext,
                                                    include_ops=bool(include_ops))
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
        rk = float(policy.get("rrf_k") or self.s.rrf_k)
        # P2.8 加权 RRF（默认关，rrf_score_weight=0 时行为与旧版完全一致）。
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
        # --- 大模型重排（2026-11-27 第二向量通道）
        # 分工：小模型负责"召回得全"，大模型负责"分得清"。只对已召回的候选重排，
        # 召回逻辑一行没动，所以原本进不了榜的仍然进不了——它只改顺序。
        # 打分沿用同一套 RRF：让 large 通道也排一次名次，按 w/(rrf_k+rank) 加到原分上。
        if self.large is not None and results and mode in ("hybrid", "vector"):
            try:
                qlg = self.large.encode_one(q, is_query=True)
                pool = int(policy.get("large_pool", 60) or 60)
                sims = self._large_sims(qlg, [r["id"] for r in results][:pool])
                if sims:
                    wlg = float(policy.get("large_weight", 1.0) or 1.0)
                    idx = {r["id"]: r for r in results}
                    for i, (mid, sv) in enumerate(sorted(sims.items(), key=lambda x: (-x[1], x[0])), start=1):
                        r = idx.get(mid)
                        if r is None:
                            continue
                        r["score"] = round(r["score"] + wlg / (rk + i), 6)
                        r["sim_large"] = round(float(sv), 4)
            except Exception as exc:
                log.warning("large rerank failed: %s", exc)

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

    # ---------- 通道方法（2026-12-12 第 50 层：从 search() 里逐段摘出，逻辑逐行未改） ----------
    # 为什么要摘：search() 本身还有 1,300 行，11 路通道挤在一个函数里，"改一处排序要
    # 心里同时装着整段"。这里只做形参搬家——每段的 SQL、阈值、日志文案全部照抄，
    # 验证口径是"17 项检索响应归一后逐字节一致"（`_pclab/tools/search_cmp.py`）。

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

    def _score_params(self, q: str, policy: dict, channels: dict) -> SimpleNamespace:
        """评分参数区：把 40 多个「一次算好、逐条候选复用」的开关集中构造一次。

        为什么要单独一个方法：这段原来散在 `search()` 里 100 行，夹在「取行」和「评分循环」之间，
        每个 `_xxx_w` 的注释都写着它治的是哪道题、为什么默认关。散着的时候，读者要判断
        「某个开关到底影响哪一步」得来回翻；收进来以后，评分用到的所有输入一次看全。

        注意这里只做「读取 policy + 预计算词表」，不做任何判分；判分仍在 `search()` 的循环里，
        引用的形式是 `_sp.xxx`。返回 `SimpleNamespace` 而不是 dict，是为了让调用处写起来
        仍像局部变量，且拼错名字会直接 AttributeError、不会静默取到默认值。
        """
        kind_w: dict[str, float] = policy.get("kind_weight") or {}
        src_w: dict[str, float] = policy.get("source_weight") or {}
        scope_w: dict[str, float] = policy.get("scope_weight") or {}
        vec_set = set(channels.get("vector") or [])
        # 2026-12-05（T-1205-66）：覆盖率加成的问句词表整个查询只切一次，
        # 不能放进下面的逐条循环（实测那样会把 p50 抬 50ms、p95 抬 200ms）。
        _cb_w = float(policy.get("coverage_boost", 0.0) or 0.0)
        _cb_terms: list[str] = term_terms(q) if _cb_w > 0 else []
        _tb_w = float(policy.get("title_boost", 0.0) or 0.0)
        _tb_terms: list[str] = term_terms(q) if _tb_w > 0 else []
        # 2026-12-07（T-281）：标题覆盖率也要认「长词拆出来的两字词」。
        # 起因：问「外部几端接进来了，千问通没通」，切词给的是「千问通」，而那条真答案
        # 标题写的是「千问」——原词一个都不沾标题，title_boost 白给不了分。
        # 把 3 字以上词的头两字/尾两字也加进来，标题沾一个就算沾。
        if _tb_terms:
            _tb_extra = []
            for _t in _tb_terms:
                if len(_t) >= 3:
                    for _sub in (_t[:2], _t[-2:]):
                        if _sub not in _tb_terms and _sub not in _tb_extra:
                            _tb_extra.append(_sub)
            if _tb_extra:
                _tb_terms = (_tb_terms + _tb_extra)[:12]
        # 2026-12-06（T-202）：整句抄问句的条目折价（policy.verbatim_query_penalty，默认 0＝关）。
        # 起因：Q56「以后 NAS 出问题优先用什么方式处理」前 4 名全是本库自己的分析笔记
        # （档案直查闸、Q56 追到底、改进方案、60 题短板），它们把问句原样抄进了正文，
        # 字面通道 5/5 全中；真答案「【铁律·NAS 优先 SSH】」importance 0.6、向量排 2477 名，
        # 被压在 8 名外。这类「讨论这个问题的笔记」不是答案，靠字面完全对得上反而最像。
        _vq_w = float(policy.get("verbatim_query_penalty", 0.0) or 0.0)
        _vq_norm = normalize(q) if _vq_w > 0 else ""
        if len(_vq_norm) < 8:
            _vq_norm = ""
        # 导入长文「标题不沾词」折价（T-202）：1.0 = 关
        _xt_w = float(policy.get("ext_titleless_penalty", 1.0) or 1.0)
        _xt_terms: list[str] = [] if _xt_w >= 1.0 else term_terms(q)
        # 2026-12-07（T-297）：问句实词在「标题」里的覆盖率加成（0 = 关）。
        # 起因：42 题真人卷子上 8 条未中，多数是「标题对得很齐的答案条，被标题更宽泛的运维/汇总条压一名」。
        # 例：问日志留多久，答案条标题就有「日志」「保留」，却排在「记忆库运维现状」后面。
        # 只认标题，不看正文——T-202 已经量过：正文前 400 字会把多跳题的 gold 带走。
        _tc_w = float(policy.get("title_cover_boost", 0.0) or 0.0)
        _tc_terms: list[str] = term_terms(q) if _tc_w > 0 else []
        # 2026-12-07（T-271）：一字不差标题命中（1.0 = 关）。整个查询只归一化一次。
        _te_w = float(policy.get("title_exact_boost", 1.0) or 1.0)
        _q_norm_full = normalize(q) if _te_w > 1.0 else ""
        # 2026-12-07（T-271）：口头日子的标题命中加成（1.0 = 关）
        _dtb_w = float(policy.get("date_title_boost", 1.0) or 1.0)
        _dv_set: set[str] = set(oral_date_variants(q)) if _dtb_w > 1.0 else set()
        # 2026-12-07（T-271）：问句里明说要「日记」，就把 diary 类抬上来（1.0 = 关）。
        # 起因：问「12 月 5 号的日记」，前几名是运维现状、审计报警——它们的标题也带 2026-12-05，
        # 但用户要的是那天记的日记本身。只有当问句里真出现「日记」才生效。
        _dyb_w = float(policy.get("diary_intent_boost", 1.0) or 1.0)
        _want_diary = _dyb_w > 1.0 and ("日记" in (q or ""))
        # 2026-12-07（T-279）：「问的是个值」（哪个/哪款/多少/多久）时，压一压讲同一件事的
        # 坑/结论条。起因：问「只读门是哪个端口」，第 1 名是「只读门的健康探针探错了端口
        # （已修）」——标题里每个词都占，字面比真事实更贴问句，但它是复盘不是答案。
        # 1.0 = 关。
        _vqm_w = float(policy.get("value_q_meta_penalty", 1.0) or 1.0)
        _is_value_q = bool(VALUE_Q_RE.search(q or "")) if _vqm_w < 1.0 else False
        # 2026-12-07（T-279 b）：问值的时候，「已修/已解决」这类结案记录的标题让位给现状条。
        # 起因：问「只读门是哪个端口」，第 1 名是「只读门的健康探针探错了端口（已修）」——
        # 它 kind=rule，上面那条按 kind 打折的规则抓不到它。1.0 = 关。
        _itp_w = float(policy.get("incident_title_penalty", 1.0) or 1.0)
        _is_value_q2 = bool(VALUE_Q_RE.search(q or "")) if _itp_w < 1.0 else False
        # 2026-12-07（T-288）：问「怎么办/怎么修」→ 标题写着修法的条抬一档（1.0＝关）。
        _fx_w = float(policy.get("fixhow_q_title_boost", 1.0) or 1.0)
        _fx_q = bool(FIX_Q_RE.search(q or "")) if _fx_w > 1.0 else False
        # 2026-12-07（T-288）：问「许不许/有没有例外」→ 标题带禁令词的条抬一档（1.0＝关）。
        _ban_w = float(policy.get("ban_q_title_boost", 1.0) or 1.0)
        _ban_q = bool(BAN_Q_RE.search(q or "")) if _ban_w > 1.0 else False
        # 2026-12-07（T-280）：问法线索——问时间/问路径，各给相关标题加成。1.0 = 关。
        _when_w = float(policy.get("when_q_title_boost", 1.0) or 1.0)
        _when_q = bool(WHEN_Q_RE.search(q or "")) if _when_w > 1.0 else False
        _path_w = float(policy.get("path_q_title_boost", 1.0) or 1.0)
        _path_q = (("目录" in (q or "")) or ("路径" in (q or "")) or ("放哪" in (q or ""))) if _path_w > 1.0 else False
        # 2026-12-07（T-288）：「报告在哪/结果存哪/脚本在哪个文件」也是问位置，但说的是「在哪」。
        # 只认「在哪 + 文件类词」的组合，避免「孩子在哪上学」这种问法也去吃路径加成。
        if (not _path_q) and _path_w > 1.0 and ("在哪" in (q or "") or "在哪个" in (q or "") or "存哪" in (q or "")):
            if any(_k in (q or "") for _k in ("文件", "报告", "存", "放", "目录", "路径", "表", "脚本", "日志", "位置", "地方")):
                _path_q = True
        # 2026-12-07（T-284）：碎片条折价 + 定义型问句的标题开头加成（两个开关都在 policy 里）。
        # 碎片条：标题＝正文、又短，是全自动抓来的一句话，不是知识。
        # 定义型：「X 是谁」时，标题以 X 开头的条才是「讲它的那条」，主题埋在句子中间只是顺带提。
        _frag_w = float(policy.get("fragment_penalty", 1.0) or 1.0)
        _idw = float(policy.get("identity_head_boost", 1.0) or 1.0)
        _id_topic = identity_topic(q) if _idw > 1.0 else ""
        # 2026-12-07（T-286）：问「怎么恢复」时，讲「怎么验/演练」的条压一档（1.0＝关）。
        _rec_w = float(policy.get("recover_intent_penalty", 1.0) or 1.0)
        # 2026-12-07（T-286）：问「具体值」时元认知类条让一档；问法不涉值时这刀不落下。
        _meta_w = float(policy.get("meta_note_value_penalty", 1.0) or 1.0)
        _fact_q = bool(_meta_w < 1.0 and FACT_VALUE_Q_RE.search(q or ""))
        # 2026-12-07（T-286）：原话留档条只有被问「原话」时才从严降权（1.0＝关）。
        _raw_w = float(policy.get("raw_event_penalty", 1.0) or 1.0)
        _raw_quote_q = bool(RAW_QUOTE_Q_RE.search(q or ""))
        # 2026-12-07（T-275）：问的是日记，日期加成只给日记标题；否则审计报警/运维现状这类
        # 标题里带同一天的条目会跟着吃 2.5 倍加成，把真日记挤下去。
        _ddw_scope = float(policy.get("diary_date_scope", 0.0) or 0.0) > 0.0
        # 2026-12-07（T-336）：这个「现在」整轮只需一个值。
        # 原本闲置降权在每个候选行里各调一次 datetime.utcnow()，150 个候选 ×
        # 10 句 = 1400 多次系统取时（实测 0.12s 纯花在这上面），而这批行的时间差
        # 只按「天」比，同一轮里差几毫秒没有任何意义。提到循环外一次算好。
        _utc_now = datetime.utcnow()
        return SimpleNamespace(
            kind_w=kind_w,
            src_w=src_w,
            scope_w=scope_w,
            vec_set=vec_set,
            _cb_w=_cb_w,
            _cb_terms=_cb_terms,
            _tb_w=_tb_w,
            _tb_terms=_tb_terms,
            _vq_w=_vq_w,
            _vq_norm=_vq_norm,
            _xt_w=_xt_w,
            _xt_terms=_xt_terms,
            _tc_w=_tc_w,
            _tc_terms=_tc_terms,
            _te_w=_te_w,
            _q_norm_full=_q_norm_full,
            _dtb_w=_dtb_w,
            _dv_set=_dv_set,
            _dyb_w=_dyb_w,
            _want_diary=_want_diary,
            _vqm_w=_vqm_w,
            _is_value_q=_is_value_q,
            _itp_w=_itp_w,
            _is_value_q2=_is_value_q2,
            _fx_w=_fx_w,
            _fx_q=_fx_q,
            _ban_w=_ban_w,
            _ban_q=_ban_q,
            _when_w=_when_w,
            _when_q=_when_q,
            _path_w=_path_w,
            _path_q=_path_q,
            _frag_w=_frag_w,
            _idw=_idw,
            _id_topic=_id_topic,
            _rec_w=_rec_w,
            _meta_w=_meta_w,
            _fact_q=_fact_q,
            _raw_w=_raw_w,
            _raw_quote_q=_raw_quote_q,
            _ddw_scope=_ddw_scope,
            _utc_now=_utc_now,
        )

    def _score_rows(self, rows: list[Any], fused: dict[str, float], sim_of: dict[str, float],
                     chan_trace: dict[str, dict], expanded_ids: set[str], q: str,
                     policy: dict, explain: bool, _sp: SimpleNamespace) -> list[dict]:
        """评分主循环：每条候选算一个 multiplier，乘上融合分，再拼成结果 item。

        从 `search()` 原样搬出 361 行（0.6.12），**判分规则一行未改**。为什么值得单独立一个方法：
        这里叠了二十多道「折价/加成」，每一道的注释都在记它治的是哪道题、实测亏了多少分、
        为什么默认关。散在 `search()` 里时，读的人要在几百行编排里找它们；现在这块自成一节，
        `sp`（`_score_params` 的返回值）把 42 个输入一次摆出来，改一条规则时能直接看到
        「它读哪些输入、乘在哪一步」。

        输入一个不改：`rows` / `fused` / `sim_of` / `chan_trace` / `expanded_ids` / `explain` /
        `q` / `policy` / `sp`。输出是排好序之前的扁平列表（排序与收尾仍在 `search()`，
        因为那里还要做「纯联想条押后」「大模型重排」「截断到 k*3」）。
        """
        out: list[dict] = []
        for row in rows:
            mid = row["id"]
            r = float(row["retention"] or 1.0)
            mult = 1.0
            mult *= 0.92 + 0.08 * float(row["importance"])
            # 2026-12-05（T-1205-97）：原来这里是 0.88 + 0.12R。R 实测均值 0.996、
            # 掉到 cold 阈值要 130 天以上，这一项最多只打 12% 折，等于忘不忘都一样。
            # 保留 4% 的 R 分量（重要度+频次的信息还在里面），真正的「多久没用」
            # 交给 recency_factor 按天分档打，档位在 policy 里可调。
            mult *= 0.96 + 0.04 * r
            mult *= recency_factor(row, policy)
            mult *= 0.94 if row["state"] == "cold" else 1.0
            # 自动抓取的原始流水（"主人说：xxx"）轻微降权（2026-11-28）。
            # 实测：这 339 条直接删掉要掉 4 题（37→33），因为它们在关系图里当"中转站"，
            # 删了会让别的条目断链；但让它们占着答案位也不对（用户问一句它原样排第一）。
            # 压到 0.8 后 pass@1 从 37 涨到 39，pass@3 保持 51 —— 桥还在，位让出来了。
            if "auto-capture" in (row["tags"] or ""):
                mult *= float(policy.get("autocap_weight", 1.0))
            # 实验日志条降权（2026-11-28）。这类"某次跑分结论"是项目日志，不是用户知识，
            # 但正文里塞满 SU/插件/显卡/记忆库这些词，会抢同主题问题的第一位——
            # 实测 Q68 第 1 名就是刚写进去的"80 题新尺子"那条，把真正的答案压到第 2。
            # 用标签单独压，不动 scope_weight，免得连真实的运维记录一起压掉。
            if "exp-log" in (row["tags"] or ""):
                mult *= float(policy.get("explog_weight", 1.0))
            # 2026-11-30：过期条降权。有些长文档整篇讲的是"本机版"旧状态，
            # 正文第一句自己就写"地址已过期、只作历史参考"，但 5061 字的长文
            # 靠体量和标题仍然抢第一（尺子 Q12：现行答案「聚合·desktop」被它压在第 2）。
            # 不删、不归档 —— 历史排错还要看；只是不让它冒充现行答案。
            if "stale" in (row["tags"] or ""):
                mult *= float(policy.get("stale_weight", 1.0))
            # 每日记忆衰减：试过，否决（2026-11-28）。daily_weight=0.8 时 80 题 pass@3 71→70、
            # 60 题 55→54；0.6 时 80 题 55→54、60 题 44→43。掉的正是日记条承载的题：
            # Q64「Win11 配置」2→4→6、Q15「孩子数学作业」pass@3 丢、Q65「管理型AI提示词」1→3。
            # 原因：日记条虽然是噪音，但每天的硬件/作业/进度都记在里面，一刀切等于把真信息一起压了。
            # 别再试。真要治，只能"同族只留最新"，不能整体降权。
            mult *= float(_sp.kind_w.get(row["kind"], 1.0))
            mult *= float(_sp.src_w.get(row["source"], 1.0))
            # 2026-12-05（T-1205-66）：词级覆盖率加成（policy.coverage_boost，默认 0 关闭）。
            # 目的不是提高命中数（现在 63/63 已经满），而是把"第一名和第二名只差 0.003"
            # 这种摇摇欲坠的排序拉开——下一步任何调参都不至于把它晃掉。
            if _sp._cb_w > 0 and _sp._cb_terms:
                _cov = term_coverage_of(_sp._cb_terms, row["title"], row["content"])
                if _cov > 0:
                    mult *= 1.0 + _sp._cb_w * _cov
            # 2026-12-06（T-201）：标题命中加成（policy.title_boost，默认 0 关闭）。
            # 起因：闸里四道未中首位的题，有三道第一名是「讲检索系统的笔记」而不是答案——
            # Q56「NAS 出问题优先怎么处理」第 1 是「档案直查加问句类型闸，只拦优先和要不要」，
            # 真答案「【铁律·NAS 优先 SSH】」标题里 query 词一个不缺却排不上。
            # 正文里塞满关键词的长笔记能蹭分，标题是作者亲手贴的标签，信噪比更高。
            # 只在标题里出现 query 词才给加成，按命中词占比线性加，不改变没命中的条目。
            if _sp._tb_w > 0 and _sp._tb_terms:
                _tt = normalize(row["title"] or "")
                if _tt:
                    _th = sum(1 for _t in _sp._tb_terms if _t in _tt)
                    if _th:
                        mult *= 1.0 + _sp._tb_w * (_th / len(_sp._tb_terms))
            # 2026-12-07（T-271）：一字不差的标题命中加成（policy.title_exact_boost，默认 0 关闭）。
            # 起因：主人把标题整条打出来问「豆包每日记忆 2026-12-05」，第 1 名却是 12-04 那条——
            # 因为 12-05 那条 4168 字，被 length_penalty 按长度折了分；字数多的标题条永远打不过字数少的同族条。
            # 判断：用户能把标题一字不差敲出来，说明他要的就是这一条，这时「字数」不该参与比较。
            if _sp._te_w > 1.0:
                _tt2 = normalize(row["title"] or "")
                if _tt2 and _sp._q_norm_full:
                    if _tt2 == _sp._q_norm_full or _tt2.replace(" ", "") == _sp._q_norm_full.replace(" ", ""):
                        mult *= _sp._te_w
            # 2026-12-07（T-271）：问句点了日子（「12 月 5 号的日记」），标题里写着那天的条目优先。
            # 起因：12-05 那条日记标题就是「豆包每日记忆 2026-12-05」，正文 4168 字，
            # 长正文被 length_penalty 折分，永远打不过标题同族但更短的 12-04 那条。
            # 只对问句里真有「N 月 N 号」的情况生效，别的问法不动。
            if _sp._dtb_w > 1.0 and _sp._dv_set:
                _tit = str(row["title"] or "")
                if any(_v in _tit for _v in _sp._dv_set):
                    _tit_is_diary = ("每日记忆" in _tit) or ("日记" in _tit) or (str(row["kind"] or "") == "diary")
                    if (not _sp._want_diary) or (not _sp._ddw_scope) or _tit_is_diary:
                        mult *= _sp._dtb_w
            # 问句明说要日记，就把 diary 类抬上来（T-271）
            if _sp._want_diary and str(row["kind"] or "") == "diary":
                mult *= _sp._dyb_w
            # 2026-12-07（T-279）：没在问日记，就别让日记条占答案位。
            # 日记正文里天天写着备份、容器、端口这些词，主题词全覆盖，很容易把
            # 「最近一次备份成功是什么时候」这种具体问句的真答案压下去。
            if (not _sp._want_diary) and str(row["kind"] or "") == "diary":
                mult *= float(policy.get("diary_offtopic_penalty", 1.0) or 1.0)
            # 2026-12-07（T-279）：问值的时候，复盘的坑/结论条让位给事实条。
            if _sp._is_value_q and str(row["kind"] or "") in ("pitfall", "lesson", "conclusion"):
                mult *= _sp._vqm_w
            # 2026-12-07（T-279 b）：问值时，标题挂「（已修）」的病例条让位给现状条。
            if _sp._is_value_q2 and INCIDENT_TITLE_RE.search(str(row["title"] or "")):
                mult *= _sp._itp_w
            # 2026-12-07（T-288）：问「怎么办」时，标题自己写着修法的条抬一档。
            # 调参类条（标题讲「加成/杠杆/权重」）不许吃这个加成，否则它自己也能凑上「怎么修」。
            if _sp._fx_q:
                _tit_fx = str(row["title"] or "")
                if FIX_TITLE_RE.search(_tit_fx) and not _TUNE_META_RE.search(_tit_fx):
                    mult *= _sp._fx_w
            # 2026-12-07（T-288）：问「许不许/有没有例外」时，标题带禁令词的条抬一档。
            if _sp._ban_q and BAN_TITLE_RE.search(str(row["title"] or "")):
                mult *= _sp._ban_w
            # 2026-12-07（T-280）：问时间/问路径，标题里对应写着这些的条往前提。
            if _sp._when_q and WHEN_TITLE_RE.search(str(row["title"] or "")) and not _TUNE_META_RE.search(str(row["title"] or "")):
                # 2026-12-07（T-281）：调参类条（标题讲「加成/杠杆/权重」）不许吃这个加成。
                # 实测「问时间/问路径的标题加成」这条自己标题里就带「时间」，问「备份成功是什么
                # 时候」时它靠 1.2 倍把真答案（备份心跳）顶到第 2——尺子里唯一退步的那题。
                # 2026-12-07（T-285）：分两档——标题写「最近一次/心跳/上次」的是直接记着那个时间，
                # 吃满额；只写「时间/多久/周期」的只是话题相关，吃开方后的折中力度。
                if WHEN_TITLE_STRONG_RE.search(str(row["title"] or "")):
                    mult *= _sp._when_w
                else:
                    mult *= _sp._when_w ** 0.5
            if _sp._path_q and PATH_TITLE_RE.search(str(row["title"] or "")):
                mult *= _sp._path_w
            # 2026-12-07（T-284）：碎片条折价——标题和正文一字不差、又不到 30 字。
            if _sp._frag_w < 1.0:
                _ft = normalize(row["title"] or "")
                if _ft and len(_ft) < 30 and _ft == normalize(row["content"] or ""):
                    mult *= _sp._frag_w
            # 2026-12-07（T-284）：定义型问句「X 是谁」——标题开头就是「X 是/｜」的条优先。
            # 只认「主题词紧跟着是/｜」（「助手是谁｜…」「助手｜…是…」），
            # 不然「助手发的视频配音用女声」这种也叫「以助手开头」，会跟着吃加成排到第 1。
            if _sp._idw > 1.0 and _sp._id_topic:
                _idt = normalize(row["title"] or "")
                if _idt and _idt.startswith(_sp._id_topic):
                    _rest = _idt[len(_sp._id_topic):len(_sp._id_topic) + 2]
                    if _rest[:1] in ("是", "｜", "（", "(", ":", "："):
                        mult *= _sp._idw
            # 2026-12-07（T-286）：问「怎么恢复」不是问「怎么验」。
            # 实测「备份怎么恢复」第 1 名一直是「恢复演练怎么验备份能用」——两条标题都写「恢复」，
            # 字面打平，而演练条正文更细、分更高。判据很窄：问句里出现「怎么恢复/如何恢复/
            # 恢复步骤/怎么还原」且**没提**验/演练/测试，就把标题讲「验/演练」的条压一档。
            if _sp._rec_w < 1.0 and (not RECOVER_VERIFY_CUE_RE.search(q or "")) and RECOVER_Q_RE.search(q or ""):
                if RECOVER_VERIFY_TITLE_RE.search(str(row["title"] or "")):
                    mult *= _sp._rec_w
            # 2026-12-07（T-284）：同上，定义型问句里「规矩/指令」类条让位给「讲它是什么」的条。
            # 只压「正文或标题里真提到这个主题」的规矩条——不然全库所有规矩条一起打折，
            # 会把一批本来正常的候选压到相关度地板以下（实测「助手是谁」返回条数从 46 掉到 6）。
            #
            # 2026-12-11（R6）：标题**以主题开头**的规矩条不吃这一刀。
            # 起因：问「某人是谁」，答案本身就是一条 kind=rule 的人格卡，标题「某人是谁｜傲娇鱼…」；
            # 它既吃到 identity_head_boost×1.6，又被这条 ×0.7 打回去（净 1.12），
            # 结果被「持续优化某人，让它更像人」（sim 0.717）和「登录「某人」抖音号」压到第 2、第 3；
            # 换个说法「某人是谁呀」甚至掉到第 4。
            # 这条折价的本意是压「顺带提到主角的规矩条」，标题以主题开头的条是"讲它的那条"，不是顺带。
            if _sp._idw > 1.0 and _sp._id_topic and str(row["kind"] or "") in ("rule", "pitfall"):
                _irt = normalize(row["title"] or "")
                if not _irt.startswith(_sp._id_topic):
                    if _sp._id_topic in _irt or _sp._id_topic in (row["content_norm"] or ""):
                        mult *= float(policy.get("identity_rule_penalty", 1.0) or 1.0)
            # 2026-12-07（T-286）：问「具体值」时，谈本库自身的元认知条让一档（1.0＝关）。
            # 同上那题的教训：光靠「整句抄了问句」还不够——这类条只要沾上几个词就能挤进前列，
            # 而它一个字都答不出「最近一次是几点」。判据只看**标题**里的自指词：
            # 第二版查了正文前 400 字，把「减重周期怎么算」也带走了（正文提到记忆库），
            # 多跳推理题 gold 从第 1 掉到第 4。标题才是「这条在讲什么」的可靠信号。
            if _sp._meta_w < 1.0 and _sp._fact_q and str(row["kind"] or "") in ("insight", "conclusion", "reflection", "plan"):
                if SELF_REF_CUE_RE.search(str(row["title"] or "")):
                    mult *= _sp._meta_w            # 2026-12-07（T-286）：自动留档的「原话条」不是答案，是证据。
            # 2026-12-11（S21c）：问「具体值」时，规矩/纪律/口径条（kind=rule/pitfall）让一档
            # （policy.rule_value_q_penalty，1.0＝关）。起因：40 题「房子多大面积」第 1、第 2 名
            # 是两条 kind=rule —— 一条讲「工具报大面积故障先修工具」，一条正文抄着「我住的房子
            # 多大面积」讲卡片该怎么答，真答案「家约 90 平」（kind=note，0.25 分）被压到第 4。
            # 规矩条正文长、爱把例子问句原样抄进去，字面通道天然吃满，可它答不出「多大」。
            # 两道闸：①问句确实在问值（FACT_VALUE_Q_RE，与 meta_note_value_penalty 同一把尺）；
            # ②问句没在问「规矩/纪律/口径/怎么办」——问规矩时规矩条就是答案，不折。
            _rulev = float(policy.get("rule_value_q_penalty", 1.0) or 1.0)
            if _rulev < 1.0 and _sp._fact_q \
                    and str(row["kind"] or "") in ("rule", "pitfall") \
                    and not RULE_INTENT_Q_RE.search(q or ""):
                mult *= _rulev
            # 实测「成交量放大怎么算」：第 1 名是一条 event 条「只回两行，不要调用工具：第一行
            # 『角色：<你的身份>』…」（0.201，like 通道 13 个词全中），而真口径条虽然标题一字
            # 不差（trace 里 title_x=1）只有 0.174。这类条是 auto-capture 的原话留档，
            # 字面长、词全，天然吃满倒排；它答不出「怎么算」。只有问句明说「原话/我说过」
            # 时才当答案用。
            if _sp._raw_w < 1.0 and str(row["kind"] or "") == "event" and not _sp._raw_quote_q:
                try:
                    _tg = str(row["tags"] or "")
                    _sc = str(row["scope"] or "")
                except Exception:  # noqa: BLE001
                    _tg, _sc = "", ""
                if "auto-capture" in _tg or _sc == "bank":
                    mult *= _sp._raw_w

            # 整句抄问句的条目折价（T-202）：notes about the query ≠ the answer
            if _sp._vq_norm and _sp._vq_norm in (row["content_norm"] or ""):
                mult *= _sp._vq_w
                # 2026-12-07（T-286）：元认知类条（insight/conclusion/reflection/plan）整句抄了问句，
                # 再压一档。实测我写的教训条「问时间的题：源条按 top×1.05 抬顶…」正文第一句就是
                # 「记忆库最近一次备份成功是什么时候」，0.85 折完还剩 0.761，把真心跳条（0.29）
                # 压到第 4——尺子因此从 72/72 掉到 71/72。这类条讲的是"这个题怎么修"，
                # 不是"最近一次备份是什么时候"，字面全中反而是最强的干扰。
                # 同样要「标题自指」才动手：第二版没加这道闸，「减重周期怎么算」（kind=insight，
                # 正文有问法行）被连带压到 0.165，多跳推理题 gold 掉到第 4。
                if str(row["kind"] or "") in ("insight", "conclusion", "reflection", "plan") \
                        and SELF_REF_CUE_RE.search(str(row["title"] or "")):
                    mult *= float(policy.get("verbatim_meta_penalty", 1.0) or 1.0)
            # 2026-12-06（T-202）：导入长文「标题不沾词」折价（policy.ext_titleless_penalty，默认 0）。
            # 起因：EdgeEver 导入的分析/复盘长文（scope=ext:edgeever）常因正文里顺带提到某个词
            # 挤进真人问题的前几名；但用户真去问「某篇笔记讲了什么」时，标题一定沾词。
            # 所以只折「标题一个问句词都不沾」的那种，标题沾词的照原价——两头都保。
            if _sp._xt_w < 1.0 and str(row["scope"] or "") == "ext:edgeever" and _sp._xt_terms:
                _xtt = normalize(row["title"] or "")
                if not any(_t in _xtt for _t in _sp._xt_terms):
                    mult *= _sp._xt_w
            # 2026-12-07（T-281）：问的不是「考卷/尺子」时，别让评测台自己的条抢答。
            # 起因：问「外部几端接进来了，千问通没通」，第 1 名永远是「考卷不能进检索池」
            # ——它正文长、术语密，向量和字面都排第 1，把真正写着「千问」的那条压到第 3。
            # 这类条只对「问怎么建尺子/怎么评」有用，对别的问句纯属噪声。
            # 只在问句本身没提这些词（考卷/尺子/基线/判据/题面/评测）时打折。
            _emp = float(policy.get("eval_meta_penalty", 1.0) or 1.0)
            if _emp < 1.0 and _EVAL_META_RE.search(row["title"] or ""):
                if not _EVAL_META_CUE_RE.search(q or ""):
                    mult *= _emp
            # 2026-12-07（T-297）：问句实词在标题里的覆盖率（只认标题，不认正文）。
            # 命中 1 个词给 1+_tc_w/n，全中的话乘 1+_tc_w。例：3 个词中 2 个 → 1+_tc_w*0.667。
            if _sp._tc_w > 0 and _sp._tc_terms:
                _ttl = normalize(row["title"] or "")
                if _ttl:
                    _tc_hit = sum(1 for _t in _sp._tc_terms if _t in _ttl)
                    if _tc_hit:
                        mult *= 1.0 + _sp._tc_w * ((_tc_hit / float(len(_sp._tc_terms))) ** 2)
            # 专有名词加权（2026-12-03，默认关）。
            # 起因：Q41 改写里明写「ComfyUI」，期望条标题就是「【铁律·ComfyUI 串行】」，
            # 却召不回前 8；单独用「ComfyUI」查也只排第 4。中文分词把英文串切碎、
            # 向量对英文串又不敏感，结果是"字面明摆着有，通道都接不住"。
            # 命中 1 个给 +pb，命中 2 个给 +2*pb，3 个及以上封顶 3*pb（乘数上限 1+3*pb）。
            pnb = float(policy.get("proper_noun_boost", 0.0) or 0.0)
            if pnb > 0:
                _nh = proper_noun_hits(q, row["title"], row["content"])
                if _nh:
                    mult *= 1.0 + pnb * min(_nh, 3)
            # 规矩条不打折（2026-11-28 补）。
            # 起因：给 legacy-meow 一刀切打 0.55 折，是为了压掉那批旧的技术闲聊，
            # 结果连主人定下的铁律、授权、口径一起压了 —— 60 题尺子当场从 pass@1 38
            # 掉到 25，21 道退步题的期望答案 26 条全在 legacy-meow，而且大半带"铁律"字样。
            # 判断：scope 粗细不够，得看"这条是不是规矩"。带 rule-core 标签或 kind=rule 的免折。
            if row["kind"] == "rule" or "rule-core" in (row["tags"] or ""):
                mult *= float(policy.get("rule_core_weight", 1.0))
            else:
                mult *= float(_sp.scope_w.get(row["scope"], 1.0))
            # 分块只是"进入长文内部的入口"，同分下不该和整条事实/结论平起平坐
            if row["kind"] == "doc_chunk":
                mult *= float(policy.get("chunk_weight", 0.65))
            # P0：短闲聊事件降权（"我准备睡觉了 晚安"这类会靠语义相近挤掉真答案）
            if row["kind"] == "event":
                pen = float(policy.get("event_short_penalty", 0.78))
                if len(event_body(row["content"])) < 20:
                    mult *= pen
            # P0 调优项：长文本轻度惩罚（长文档靠"词多"蹭分，短而准的条目被压）
            lp = float(policy.get("length_penalty", 0.0))
            if lp > 0:
                mult *= max(0.6, 1.0 - lp * min(len(row["content"]) / 2000.0, 1.0))
            # P0 新增（2026-11-28）：极短且不沾题的条目降权。默认关闭（1.0）。
            # 靶子是那类十几字的生活记录——「家里客厅那面墙改贴墙布，由老婆决定」。
            # 它在 60 题里同时霸住 Q17「墙面用什么材料更环保」和 Q29「墙布品牌欧亚」的第 1 名：
            # 正文短到向量只剩"墙/墙布"两个概念，跟任何沾"墙"字的问句都高相似度，
            # 可用户问的是"什么材料""什么品牌"，它一个字都没回答。
            # 只在「正文短」且「查询实字覆盖低」两个条件同时成立时触发，
            # 所以「NAS 端口 7788」这种短而精确的条目打不到（它覆盖率接近 1）。
            svp = float(policy.get("short_vague_penalty", 1.0) or 1.0)
            if svp < 1.0:
                sv_len = int(policy.get("short_vague_len", 40) or 40)
                if len(row["content"] or "") < sv_len:
                    sv_cov = float(policy.get("short_vague_cov", 0.4) or 0.4)
                    if kw_coverage(q, row["title"], row["content"]) < sv_cov:
                        mult *= svp
            # 2026-11-29：只在字面通道命中、向量一点没命中、且正文很短的条目降权。
            # 靶子：问「我用什么输入法」，fts 第 1 名是「孩子：家人，生日 2019-08-16」——
            # 正文里根本没有"输入法"三个字，是 trigram 把"我用什么"切碎后误命中；
            # 它正文才 100 来字，bm25 分数天然比长文高，于是把真答案「小狼毫」压到第 2。
            # 只在「语义完全不沾」+「短」两个条件同时成立时打折，lexical 正解打不到
            # （正解正文长，或语义也能命中）。
            fsp = float(policy.get("fts_only_short_penalty", 1.0) or 1.0)
            if mid not in _sp.vec_set:
                fsl = int(policy.get("fts_only_short_len", 120) or 120)
                _clen = len(row["content"] or "")
                if fsp < 1.0 and _clen < fsl:
                    mult *= fsp
                elif _clen >= fsl:
                    # 2026-11-30：长条档（尺子 Q12）。
                    # 原来的短条档挡不住长条：「铁律·安装目录」312 字，正文只有"DSH 本体"
                    # 三个字沾题，向量完全没召回（sim=0.0），却凭 FTS 第 1 + 热度排到第一，
                    # 把 sim 0.4744 的聚合条压在第 3。「DSH 网关监听端口」问的是端口，
                    # 安装目录这条一个字都没回答。
                    # 但不能一刀切（试过 0.72 直降，Q07「WorkBuddy 是什么」的答案也是
                    # 向量零召回靠字面命中，被一起打到第 6，pass@1 21→20）。
                    # 区别在标题：Q07 答案标题就是"workbuddy｜WorkBuddy 作为…"，标题真沾题；
                    # Q12 那条标题是"铁律·安装目录"，一个字都不沾。所以只罚"标题不沾题"的长条。
                    flp = float(policy.get("fts_only_long_penalty", 1.0) or 1.0)
                    if flp < 1.0:
                        tcov = kw_coverage(q, row["title"])
                        if tcov < float(policy.get("fts_only_long_title_cov", 0.3) or 0.3):
                            mult *= flp
            # 2026-12-06：闲置降权（默认关，说明见 _init_policy）。
            # 位置在 length_penalty 之后、score 之前，和其他 P0 惩罚同级；
            # 不写到上面那几个分支里，是因为它跟内容长短、通道无关，只跟时间有关。
            # 2026-12-11（R1）：原来叫 _ip / _ifull / _iimp。这库里真有 IP
            # （selfverify_ip、client_ip_map），`_ip` 会被读成"地址"；改名对齐 policy 键名。
            idle_penalty = float(policy.get("idle_penalty", 0.0) or 0.0)
            if idle_penalty > 0.0:
                idle_full_days = float(policy.get("idle_full_days", 90) or 90)
                idle_immune_importance = float(policy.get("idle_immune_imp", 0.9) or 0.9)
                if float(row["importance"] or 0.0) < idle_immune_importance:
                    _la = (row["last_access_at"] or row["created_at"] or "")[:19]
                    try:
                        _t = datetime.strptime(_la, "%Y-%m-%dT%H:%M:%S")
                        if (_sp._utc_now - _t).days > idle_full_days:
                            mult *= max(0.5, 1.0 - idle_penalty)
                    except Exception:
                        pass
            score = fused[mid] * mult
            # 2026-12-07（T-336）：只要 tags，别为了它把整行 dict 化。
            # 原来写 _to_dict(row)["tags"] —— 每个候选行都 dict(row) 复制一遍整行
            # （content 动辄几千字），再对 tags/entities/meta 三个字段各跑一次 json.loads，
            # 结果只取走 tags。实测 _to_dict 被调 1563 次花 0.18s，纯浪费。
            try:
                _tags_j = row["tags"]
                _tags_v = json.loads(_tags_j) if isinstance(_tags_j, str) else (_tags_j or [])
            except Exception:
                _tags_v = []
            # 2026-12-07（T-357）：带出「谁说的」。她说群友听来的话和主人亲口说的话，
            # 分量应该不一样；原来检索结果里压根没这个信息，注入提示词时只能一视同仁，
            # 把群里抢名号的话当成主人的规矩往外说。
            # 只对 meta 里真含 talker 的做 json.loads —— 全库九千多条，逐条解析是白花时间。
            _tk = ""
            # 2026-12-10（题库线 21ab）：顺手带出「这件事发生在哪天」。
            # 起因是量了一次「让时间参与排序」：前 2/3/5 条里挑最新的，@1 从 56.5 掉到
            # 38.7 / 27.4 / 14.5 —— 绝大多数问题问的不是「最新的那条」，粗暴按时间排会压掉正解。
            # 所以时间不参与打分，只作为字段吐出来，让上层（人眼看、或程序自己判）去用。
            _ev = ""
            try:
                _mj = row["meta"]
                if _mj and ("talker" in _mj or "event_at" in _mj):
                    _mv = json.loads(_mj) if isinstance(_mj, str) else _mj
                    _mv = _mv or {}
                    _tk = str(_mv.get("talker") or "")
                    _ev = str(_mv.get("event_at") or "")
            except Exception:
                _tk, _ev = "", ""
            item = {
                "id": mid,
                "kind": row["kind"],
                "scope": row["scope"],
                "title": row["title"],
                "content": row["content"],
                "tags": _tags_v,
                "source": row["source"],
                "talker": _tk,
                "importance": round(float(row["importance"]), 3),
                "retention": round(r, 3),
                "state": row["state"],
                "created_at": row["created_at"],
                "last_access_at": row["last_access_at"],
                "score": round(score, 6),
                "sim": round(sim_of.get(mid, 0.0), 4),
            }
            if _ev:
                item["event_at"] = _ev      # 只给字段，不参与打分（见上面的实测）
            if explain:
                item["trace"] = chan_trace.get(mid, {})
                if mid in expanded_ids:
                    item["expanded"] = True
            out.append(item)
        return out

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

    def _search_finalize(self, ctx: "SearchCtx"):
        """S3（T-429 P2-3）：search 的尾段原样搬出（父条折叠／画像置顶／出口护栏／响应整形）。

        2026-12-12：入参从 23 个位置参数收成 SearchCtx（纯形参搬家，逻辑未改）。
        """
        results = ctx.results
        channels = ctx.channels
        policy = ctx.policy
        k = ctx.k
        q = ctx.q
        q_raw = ctx.q_raw
        scope = ctx.scope
        scopes = ctx.scopes
        as_of = ctx.as_of
        include_archived = ctx.include_archived
        include_raw = ctx.include_raw
        include_ops = ctx.include_ops
        touch = ctx.touch
        trace = ctx.trace
        with_profile = ctx.with_profile
        client = ctx.client
        typo_applied = ctx.typo_applied
        expanded_ids = ctx.expanded_ids
        prefetch_where = ctx.prefetch_where
        params_promote = ctx.params_promote
        _id_topic = ctx._id_topic
        t0 = ctx.t0
        _t_ch = ctx._t_ch
        # --- P1-C：命中的是分块时，把父条一起顶上来（父摘要给上下文，块给细节）
        results = self._chunk_parent_promote(results, k, policy, where=prefetch_where, params=params_promote)
        # 2026-12-07（T-285）：定义型问句（「X 是谁 / X 是什么」）把「标题开头就是 X 是/｜」的条钉到第 1。
        # 起因：「助手是谁」的第 1 名一直是「助手发的视频配音用女声」（preference，0.158）——
        # 一条 15 字的指令，靠向量排第 2 就拿下冠军；真正的身份条靠加成只到 0.090 排第 3。
        # 判据很硬：标题必须以主题词开头、紧跟一个字是「是/｜/（/:」。命中就钉第 1，
        # 分数补到榜首 1.02 倍（不是伪造高分，只是让「问它是什么」这个问题由它来答）。
        if _id_topic:
            for _ix, _it in enumerate(results):
                _tit2 = normalize(_it.get("title") or "")
                if _tit2.startswith(_id_topic) and _tit2[len(_id_topic):len(_id_topic) + 1] in ("是", "｜", "（", "(", ":", "："):
                    if _ix > 0:
                        _pin = results.pop(_ix)
                        _base = float(results[0].get("score") or 0.0) if results else 0.0
                        _pin["score"] = round(max(float(_pin.get("score") or 0.0), _base * 1.02), 6)
                        _pin["trace"] = dict(_pin.get("trace") or {})
                        _pin["trace"]["identity_pin"] = 1
                        results.insert(0, _pin)
                    break
        # --- P1-B：事实层命中 → 把来源记忆顶到头部（不替代向量，只在前面压一条）
        if str(policy.get("profile.mode") or "off").strip().lower() not in {"off", "0", "false", "no", ""}:
            results = self._profile_prepend(results, q, k, policy, where=prefetch_where, params=params_promote)
        # 2026-12-01（本轮）：出口总闸。前面两处（档案置顶、分块父条）已各修了源头，
        # 这里是保险丝：不管哪个通道、哪段后处理把已归档/已删的条目塞回来，统一在出口挡。
        # 起因是实测发现两处 `_fetch_rows(..., "1=1", ...)` 能把 archived 甚至 deleted 的条目
        # 直接放到第 1 名（档案通道还给 top*1.05 的分），等于"归档和删除双双失效"。
        # 逐个堵漏不如一把锁——以后再出同类漏法，这里会打日志报出 id 和 state，不会静默漏过。
        if results and (not include_archived or scope or scopes):
            _ids = [x["id"] for x in results]
            _rows = self.db.q(
                "SELECT id, state, scope, coalesce(valid_from,'') AS vf, coalesce(valid_to,'') AS vt "
                "FROM memory WHERE id IN (%s)" % ",".join("?" * len(_ids)), _ids)
            _meta = {r["id"]: (r["state"], r["scope"], r["vf"], r["vt"]) for r in _rows}
            _as = str(as_of).strip() if as_of else ""
            # 2026-12-03（分域注入）：出口总闸从"只管 state"扩到"同时管 scope"。
            # 起因：群聊白名单在 where 层已经挡住 owner，但画像置顶会绕过 where 把源条拉回来
            # （实测「我的微信号和手机号」照样第 1）。逐个堵不如在出口再加一道：
            # 检索限定在哪些域，出口就只放这些域，别的通道以后再怎么塞也出不去。
            _allow = set(scopes) if scopes else ({scope} if scope else None)

            def _ok(x: dict[str, Any]) -> bool:
                stt, scp, vf, vt = _meta.get(x["id"], ("active", None, "", ""))
                if not include_archived and stt not in ("active", "cold"):
                    # as_of 回看：那一刻有效的历史版本必须放出去，否则双时态等于白做。
                    # where 层已按 valid_from / valid_to 限过，这里再校一次时间——
                    # 防画像置顶、图扩散这些绕过 where 的后处理把"不适时"的历史条塞回出口。
                    if not (_as and stt in ("superseded", "archived")
                            and vf and vf <= _as and (not vt or vt > _as)):
                        return False
                if _allow is not None and scp is not None and scp not in _allow:
                    return False
                return True

            _kept = [x for x in results if _ok(x)]
            if len(_kept) != len(results):
                _drop = [(x["id"],) + _meta.get(x["id"], ("?", "?", "", ""))
                         for x in results if not _ok(x)]
                log.warning("search 出口拦截 %d 条（越域或失效）：%s", len(_drop), _drop)
                results = _kept
        # 2026-12-05：放开 ops:* 时留帽子——最多 2 条，别让 664 条经验顶掉私人问答的槽位
        if include_ops and results:
            _o = [i for i, x in enumerate(results) if str(x.get("scope") or "").startswith("ops:")]
            if len(_o) > 2:
                _dk = set(_o[2:])
                results = [x for i, x in enumerate(results) if i not in _dk]
        # 2026-12-07（T-396）：问「日记」又没说哪天，答案就是最新那一篇。
        # 起因：问「最近的日记」「日记」，第 1 名一直是「日记类记忆一次只给一篇」这条规则——
        # 它是「怎么给日记」的技术结论，不是日记内容。而下面的出口帽子只留「分数最高的那一篇」，
        # 那篇是 11-30 的，不是最新的 12-06，所以就算抬上来也答错日子。
        # 只在真问内容时动手：带「为什么/怎么/规矩/体例/格式/多少字/缺」的问法是问机制，不动。
        _ASK_META = ("为什么", "怎么", "规矩", "规则", "体例", "格式", "多少字", "缺", "没写", "报错", "坏了")
        _dvq = set(oral_date_variants(q))
        if ("日记" in (q or "")) and results and not _dvq \
                and not any(_wk in (q or "") for _wk in _ASK_META):
            try:
                _lr = self.db.q(
                    "SELECT id FROM memory WHERE kind='diary' AND state='active' "
                    "ORDER BY substr(title,-10) DESC, created_at DESC LIMIT 1")
                if _lr:
                    _lid = _lr[0]["id"]
                    _pos = next((i for i, x in enumerate(results) if x.get("id") == _lid), None)
                    if _pos is None:
                        _fr = self._fetch_rows([_lid], prefetch_where, params_promote or [])
                        if _fr:
                            _r0 = _fr[0]
                            results.insert(0, {
                                "id": _r0["id"], "kind": _r0["kind"], "scope": _r0["scope"],
                                "title": _r0["title"], "content": _r0["content"],
                                "tags": _to_dict(_r0)["tags"], "source": _r0["source"],
                                "importance": round(float(_r0["importance"]), 3),
                                "retention": round(float(_r0["retention"] or 1.0), 3),
                                "state": _r0["state"], "created_at": _r0["created_at"],
                                "last_access_at": _r0["last_access_at"], "sim": 0.0,
                                "score": 0.0, "trace": {"diary_newest": 1},
                            })
                    elif _pos != 0:
                        results.insert(0, results.pop(_pos))
            except Exception as _exc:  # noqa: BLE001
                log.warning("diary-newest failed: %s", _exc)
        # 2026-12-06（T-193）：日记帽子，同上面 ops 一章——只留最高分的 diary_cap 条。
        # diary 是「每天一篇」的流水，同一天只有一篇，多篇并列等于同一个信息重复占位；
        # 剔除后空出的槽位在下面 results[:k] 时由后面的非 diary 条自动补上（上面已留宽到 k*3）。
        _dcap = max(0, int(policy.get("diary_cap", 1) or 0))
        if results:
            # 2026-12-07（T-271）：问句里点了日子（「12 月 5 号的日记」）时，
            # 标题里正好写着那天的日记条不进帽子——问的就是那一天，不该被「每天只给一篇」砍掉。
            _dv_keep = set(oral_date_variants(q))
            _di = [
                i
                for i, x in enumerate(results)
                if str(x.get("kind") or "") == "diary" and not any(v in str(x.get("title") or "") for v in _dv_keep)
            ]
            if len(_di) > _dcap:
                _dk = set(_di[_dcap:])
                results = [x for i, x in enumerate(results) if i not in _dk]
        # 2026-12-11（S17）：同义回声降权——短条被长条"覆盖"时，短条不该压过长条。
        # 病因实测：Q36「什么事该写进记忆 什么事该写进人格」第 1 名是一条 29 字原始回声
        # （imp 0.20，就是主人的原话「记住」），第 2 名才是策展原则（imp 1.00、238 字、带授权背景）；
        # Q12 同型（第 1 名是长条里那段的回声）。这类不是"重复条占位"，是**回声冒充主角**。
        # 口径：短条的字符二元组被长条覆盖 ≥ echo_dedupe_cov，且短条重要度/正文都更小 → 打 echo_dedupe_w。
        # 实测 0.85：79 题 63/77 → **65/77**（Q12 2→1、Q36 2→1），个人 40 31/37 不变，零退步；
        # 阈值 0.55/0.60/0.65/0.70/0.80 结果完全相同，取 0.70 居中。0＝关。
        _ew = float(policy.get("echo_dedupe_w", 0) or 0)
        if 0 < _ew < 1 and len(results) > 1:
            _ecv = float(policy.get("echo_dedupe_cov", 0.70) or 0.70)

            def _bgset(s: str) -> set:
                s = re.sub(r"[\s\W_]+", "", s or "")
                return {s[i:i + 2] for i in range(len(s) - 1)}

            _sets = [_bgset((x.get("title") or "") + (x.get("content") or "")[:200]) for x in results]
            for _i, _x in enumerate(results):
                _xi, _xl = float(_x.get("importance") or 0), len(_x.get("content") or "")
                for _j, _y in enumerate(results):
                    if _i == _j:
                        continue
                    _a, _b = _sets[_i], _sets[_j]
                    if not _a or not _b:
                        continue
                    if len(_a & _b) / max(1, min(len(_a), len(_b))) < _ecv:
                        continue
                    if (_xi, _xl) < (float(_y.get("importance") or 0), len(_y.get("content") or "")):
                        _x["score"] = round(float(_x.get("score") or 0) * _ew, 6)
                        _x["trace"] = dict(_x.get("trace") or {})
                        _x["trace"]["echo_demoted"] = 1
                        break
            results.sort(key=lambda t: float(t.get("score") or 0), reverse=True)
        # 2026-12-10（S19-3）：场景开场降权。
        # 每开一个工作区就会写一条「（场景开场）你现在是「XX」这个工作区常驻的助手…
        # 请只用一句话确认已按角色卡就位」，内容是"角色扮演指令"，不是主人的记忆。
        # 实测清掉外挂切片后，Q63「你平时在什么软硬件环境里做开发」的第 1 名
        # 被「（场景开场）电脑软硬件…」以 0.229 vs 0.225 抢走——0.004 分的并列抖动，
        # 但第一名错了就是错了。这类条一律打 scene_open_w（默认 0.6）。
        _sw = float(policy.get("scene_open_w", 0.6) or 0)
        if 0 < _sw < 1 and results:
            for _x in results:
                _c = str(_x.get("content") or "")
                if "（场景开场）" in _c and ("常驻的助手" in _c or "请只用一句话确认" in _c):
                    _x["score"] = round(float(_x.get("score") or 0) * _sw, 6)
                    _x["trace"] = dict(_x.get("trace") or {})
                    _x["trace"]["scene_open_demoted"] = 1
            results.sort(key=lambda t: float(t.get("score") or 0), reverse=True)
        # 2026-12-10（S-1210）：所有者与代际降权。
        # 病因来自题库 v2 的离线复测（62 题、118 条语料、隔离实例）：
        # 20 道 @1 落空里有 15 道金标就在第 2 名，抢走第 1 的不是"更相关"，是三类错位——
        # ①问「我家的扫地机」返回「爸妈家的扫地机」（7 道：手机/仓库盘/生日/快递/青岛 vs 威海/打球）；
        # ②问「现在」返回「旧手机配置」「旧仓库盘」「路由器中间那代」；
        # ③话题长条压事实短条（这条与 echo_dedupe 同源，另议）。
        # 判据刻意保守：只认"第三方限定词"和"标题里的旧代标记"，不做模糊匹配；
        # 问句自己提到了那个第三方（比如真的问"公司那台显示器"）就不降——降的是错位，不是话题。
        _ow = float(policy.get("owner_demote_w", 0) or 0)
        _gw = float(policy.get("old_gen_w", 0) or 0)
        if (0 < _ow < 1 or 0 < _gw < 1) and results:
            _q2 = q or ""
            _self_ask = any(w in _q2 for w in ("我", "自己", "咱"))
            _now_ask = any(w in _q2 for w in ("现在", "目前", "如今", "最新", "这代", "现在用", "改成", "换成"))
            _third = ("爸妈", "父母", "老爹", "老妈", "爱人", "老婆", "老公", "孩子", "儿子", "女儿",
                      "弟弟", "妹妹", "表妹", "表弟", "同事", "邻居", "公司", "单位", "老板",
                      "客户", "上级", "另一个项目", "另一个客户", "上一个团队", "别人家")
            _oldmark = ("旧", "原", "中间那代", "第一次", "上一代", "第一代")
            _changed = 0
            for _x in results:
                _tit = str(_x.get("title") or "")
                _txt = _tit + str(_x.get("content") or "")
                _why = ""
                if 0 < _ow < 1 and _self_ask:
                    _hit = [w for w in _third if w in _txt]
                    if _hit and not any(w in _q2 for w in _hit):
                        _why = "owner"
                if not _why and 0 < _gw < 1 and _now_ask:
                    if _tit.startswith(_oldmark):
                        _why = "old_gen"
                if _why:
                    _w = _ow if _why == "owner" else _gw
                    _x["score"] = round(float(_x.get("score") or 0) * _w, 6)
                    _x["trace"] = dict(_x.get("trace") or {})
                    _x["trace"][("owner_demoted" if _why == "owner" else "old_gen_demoted")] = 1
                    _changed += 1
            if _changed:
                results.sort(key=lambda t: float(t.get("score") or 0), reverse=True)
        results = results[:k]
        if include_raw:
            self._attach_raw(results)
        if touch:
            self._touch_many([item["id"] for item in results], policy=policy)
        # 2026-12-01：search 也落召回轨迹。此前只有 recall 写 trace，
        # 于是"用 memory_search 找到答案"的客户端调 memory_feedback 会被护栏拒掉
        # （理由：该 id 不在最近召回记录里）。默认 False，评测脚本不受影响；
        # MCP 的 memory_search 传 True，真实使用才记。
        trace_id = ""
        if trace and results:
            # 2026-12-12（第 49 层）：把"哪些通道把这几条送上来"一起落库。
            # 只记最终交出去的这 k 条：每条按它的首命中通道计 top，best 记它在通道里的最好名次；
            # 再从 channels 补每通道候选条数 n。体积约 300 字节/条，够回答"这个通道还有用吗"。
            _chan_stats: dict[str, Any] = {}
            try:
                for _it in results:
                    for _nm, _rk in ((ctx.chan_trace or {}).get(_it.get("id")) or {}).items():
                        _k2 = str(_nm)
                        if _k2 == "graph_capped":
                            continue
                        _c = _chan_stats.setdefault(_k2, {"n": 0, "top": 0, "best": 0})
                        _c["top"] += 1
                        if isinstance(_rk, int) and (_c["best"] == 0 or _rk < _c["best"]):
                            _c["best"] = _rk
                for _nm, _ids in (channels or {}).items():
                    _c = _chan_stats.setdefault(str(_nm), {"n": 0, "top": 0, "best": 0})
                    try:
                        _c["n"] = len(_ids or [])
                    except Exception:
                        _c["n"] = 0
            except Exception:
                log.warning("chan stats failed", exc_info=True)
                _chan_stats = {}
            try:
                trace_id = self._record_trace("search", client, q, results, chan=_chan_stats)
            except Exception:
                log.warning("record search trace failed", exc_info=True)
        # 2026-12-04（#113）：档案直查——search 出口补一条独立事实行。
        # 病灶：_profile_prepend 只给「已被召回的源记忆」挂事实，源条没被召回时，
        # profile 表里的精确答案一条也出不来。实测：「点读笔是哪款」search 前 3 名
        # 是小狼毫/写入旁路/Q04诊断，全无关；而 inject 靠自己的直查段稳定给出
        # 「点读笔·型号 A8S」。直接调 /v1/search 的客户端（只读 MCP、面板、persona）
        # 因此少了一整块能力。
        # 默认 False：inject 自己已有直查段，若这里也开，同一条事实会出现两次。
        # 只在「全域检索」（未指定 scope）时开：profile 事实没有 scope 概念，
        # 调用方若显式限定了域，就不该收到一条绕过该域的条目。
        # 2026-12-07（T-290）：问句就是某条记忆的标题时，不插卡。
        # 抽检 150 条「拿标题当问句」，3 条被卡片顶掉第 1，其中一条是
        # 「微信 4.0 聊天库解密」被答成「微信号 zzgg008」——点名问条目，卡片答了别的事。
        # 只在标题整条相等（去掉空格）时生效，不做模糊匹配，避免把正常问句也挡了。
        _card_ok = True
        if with_profile and not scope and results is not None:
            if float(policy.get("profile.card_skip_title_exact", 1.0) or 0.0) > 0:
                try:
                    _qn_card = (normalize(q) or "").replace(" ", "")
                    if _qn_card:
                        # SQL 先用前 6 字捞候选，再在 Python 里用 normalize 比——
                        # 库里标题带全角括号、大小写、空格，直接 SQL 等值会漏
                        # （实测「tailscale｜【外网代理…】」这条就漏了，卡照样顶掉第 1）。
                        _cand = self.db.q(
                            "SELECT title FROM memory WHERE state IN ('active','cold') "
                            "AND title LIKE ? LIMIT 40", ("%" + (q or "")[:6] + "%",))
                        if any((normalize(r["title"]) or "").replace(" ", "") == _qn_card for r in _cand):
                            _card_ok = False
                except Exception:  # noqa: BLE001
                    _card_ok = True
        if _card_ok and with_profile and not scope and results is not None:
            # 2026-12-06（T-230）：改取带来源 id 的版本。原来 id 恒为空字符串，
            # 内容对但下游落不到真记忆：反馈落不了、调权算不到、评测判不了命中
            # （实测 63 题：不带直查 62/63，带直查只剩 35/63）。
            try:
                _pfd = mprofile.direct_facts_detail(self.db, q, limit=4, min_score=float(policy.get("profile.direct_min_score", 4.0) or 0.0))
            except Exception:  # noqa: BLE001
                _pfd = []
            # 2026-12-07（T-283）：问句问的就是某个主体本身时（「电脑什么显卡」里的显卡），
            # 门槛降到 3.0 并只收「主体就是这个词」的行。
            # 起因：显卡的三条事实都是 3.0 分（主体靠别名 gpu 命中，属性词没沾上），
            # 过不了 4.0 的门，于是「电脑什么显卡」整题没有卡，第 1 名是
            # 「免费开源模型选型结论」——答案 6700 XT 藏在里面，但答得不正面。
            # 只认行首主体，不认任意 3 分事实：泛事实（用户·写进记忆）行首是「用户」，
            # 问句里不会以「用户」开头，进不来。
            if not _pfd:
                _asked_words = sorted(asked_attrs(q))
                if _asked_words:
                    try:
                        _pf2 = mprofile.direct_facts_detail(
                            self.db, q, limit=6,
                            min_score=float(policy.get("profile.direct_min_score_asked", 3.0) or 0.0))
                    except Exception:  # noqa: BLE001
                        _pf2 = []
                    for _d in _pf2:
                        _ln = (_d.get("line") or "")
                        _subj, _, _rest = _ln.partition(" · ")
                        if _subj not in _asked_words:
                            continue
                        _ak = (_rest.split(" ")[0] if _rest else "").strip()
                        if _ak in PROFILE_NO_ANSWER_ATTRS:
                            continue
                        _pfd.append(_d)
                    _pfd = _pfd[:4]
            # 2026-12-07（T-286）：一次问两个属性时别只答一半。
            # 实测「我血压血糖怎么样」的卡里只有「用户 · 血压 高血压」——血糖那条同样在档案里
            # （attr=血糖，同一来源 mem_210329…），但 lookup 只认一个属性就收工，答案缺一半。
            # 补法：问句里问到、卡里又没有的属性，单独再查一次；只收
            # ①属性对得上这个词 ②来源和卡里已有行是同一条记忆（兄弟事实，不会串到别人身上）。
            if _pfd:
                try:
                    _asked_multi = sorted(asked_attrs(q))
                except Exception:  # noqa: BLE001
                    _asked_multi = []
                if len(_asked_multi) >= 2:
                    _have_attrs = []
                    _have_src = set()
                    for _d in _pfd:
                        _l0 = str(_d.get("line") or "")
                        _have_attrs.append((_l0.partition(" · ")[2].split(" ")[0] if " · " in _l0 else "").strip())
                        if _d.get("source_id"):
                            _have_src.add(_d.get("source_id"))
                    for _a in _asked_multi[:4]:
                        if any(_h and (_h.startswith(_a) or _a.startswith(_h)) for _h in _have_attrs):
                            continue
                        try:
                            _pd2 = mprofile.direct_facts_detail(
                                self.db, _a, limit=3,
                                min_score=float(policy.get("profile.direct_min_score_asked", 3.0) or 0.0))
                        except Exception:  # noqa: BLE001
                            _pd2 = []
                        for _d in _pd2:
                            _l1 = str(_d.get("line") or "")
                            _at1 = (_l1.partition(" · ")[2].split(" ")[0] if " · " in _l1 else "").strip()
                            if not _at1 or not (_at1.startswith(_a) or _a.startswith(_at1)):
                                continue
                            if _d.get("source_id") not in _have_src:
                                continue
                            if any(_l1 == str(_x.get("line") or "") for _x in _pfd):
                                continue
                            _pfd.append(_d)
                    _pfd = _pfd[:4]
                # 2026-12-07（T-283）：卡里的事实按「问句问的属性」排序，卡的 id 取第一条。
                # 实测问「我的显卡是哪一款」（问的是型号）：库里显卡有型号/显存两条同分 3.0，
                # 显存置信度 0.95 压过型号 0.90，卡就挂到了「选型结论」那条的头上，
                # 真正写着 RX 6700 XT 的「PC 硬件基线」被挤到第 2。
                _asked_ord = sorted(asked_attrs(q))
                try:
                    _qn_o = normalize(q)
                    _pfd.sort(key=lambda d: (
                        -_line_overlap(str(d.get("line") or ""), _qn_o),
                        not any((str(d.get("line") or "")).partition(" · ")[2].startswith(a)
                                for a in _asked_ord)))
                except Exception:  # noqa: BLE001
                    pass
                # 2026-12-07（T-286）：卡里只留「问到的」和「跟问句有字面重合」的事实，别顺手多答。
                # 实测「我住的房子多大面积」，卡里除了「住房面积 90 平方米」，还塞了一条
                # 「用户 · 年龄 49岁」——主人没问年龄，多答一条既占字数又容易被读成答非所问。
                # 判据：第一条永远留（它就是这张卡的理由），后面的必须 ①属性是问句问到的，
                # 或 ②这一行跟问句有两个字以上的重合。都不满足就丢。
                try:
                    _qn_f = normalize(q)
                    _keep_lines = [_pfd[0]]
                    for _d in _pfd[1:]:
                        _l = str(_d.get("line") or "")
                        _attr_f = (_l.partition(" · ")[2].split(" ")[0] if " · " in _l else "").strip()
                        if (_attr_f and any(_attr_f.startswith(a) or a.startswith(_attr_f) for a in _asked_ord)) \
                                or _line_overlap(_l, _qn_f) >= 2:
                            _keep_lines.append(_d)
                    _pfd = _keep_lines[:4]
                except Exception:  # noqa: BLE001
                    pass
                _sids = [d.get("source_id") for d in _pfd if d.get("source_id")]
                _note = {
                    "id": (_sids[0] if _sids else ""), "kind": "fact", "scope": "__profile__",
                    "title": "档案直查（结构化事实，按问句精确匹配）",
                    "content": "；".join([d["line"] for d in _pfd]), "tags": "", "source": "profile",
                    "importance": 1.0, "retention": 1.0, "state": "active",
                    "created_at": "", "last_access_at": "", "score": 1.0, "sim": 0.0,
                    "profile_source_ids": _sids,
                    "trace": {"profile": 1}, "profile_direct": True,
                }
                # 2026-12-07（T-283）：问「什么时候/最近一次」，而卡里的事实没有一条是时间类，
                # 卡就不许坐第 1。实测「记忆库最近一次备份成功是什么时候」：卡挂着「备份方案」
                # （近14天逐日快照…），按 1.0 坐到第 1，真正记着 03:50 那次成功的心跳条掉到第 4。
                # 卡降一位即可——它仍是备选答案，只是把「谁答得更准」让给带时间的记忆。
                _when_q = bool(WHEN_Q_RE.search(normalize(q)))
                _time_attrs = ("时间", "日期", "最近", "心跳", "成功时间", "备份时间")
                _has_time_fact = any(
                    any(t in (str(d.get("line") or "")) for t in _time_attrs) for d in _pfd)
                _pos = 1 if (_when_q and not _has_time_fact and results) else 0
                # 2026-12-07（T-285）：问时间的题里，如果前三条中有一条自己就写着
                # 「最近一次/时间/多久/周期」，卡让到它后面，别卡在它们上面。
                # 实测「记忆库最近一次备份成功是什么时候」：卡挂着「备份方案」坐第 2，
                # 把真记着 03:50 那次成功的「备份心跳｜最近一次备份成功时间」按在第 3。
                if _pos > 0:
                    _fti = next((i for i, _x in enumerate(results[:3])
                                 if WHEN_TITLE_RE.search(str(_x.get("title") or ""))), None)
                    if _fti is not None:
                        _pos = _fti + 1
                # 2026-12-07（T-291）：卡的分要跟着位次走，不许再恒为 1.0。
                # 实测「记忆库最近一次备份成功是什么时候」：卡被让到第 2（_pos=1），分还是 1.0，
                # 结果列表成了 0.265 → 1.0 → 0.236，分数倒挂。只要客户端按分排一次序、或把分当
                # 置信度显示，看到的就是「第 2 名比第 1 名更像答案」。改成夹在前后两名中间。
                if _pos > 0 and results:
                    _s_prev = float(results[_pos - 1].get("score") or 0.0)
                    _s_next = float(results[_pos].get("score") or 0.0) if _pos < len(results) else 0.0
                    _note["score"] = round((_s_prev + _s_next) / 2.0, 6) if _s_next < _s_prev \
                        else round(_s_prev * 0.999, 6)
                results.insert(_pos, _note)
                # S1-2026-12-10：卡是插在 results[:k] 之后才进来的，两种情况会破契约——
                # ①卡的 id 就是前面某条的 id（同一条记忆既当卡片又当普通结果），同一个 id 出现两次；
                # ②条数变成 k+1。客户端按条数遍历/去重时都会错位。
                # 保留先出现的那条（卡在前就留卡），再按 k 截断。
                _seen: set[str] = set()
                _ded: list[dict[str, Any]] = []
                for _x in results:
                    _xid = str(_x.get("id") or "")
                    if _xid:
                        if _xid in _seen:
                            continue
                        _seen.add(_xid)
                    _ded.append(_x)
                results = _ded[:k]
        if str(policy.get("debug.timing") or "") == "on":
            log.warning("search-timing ch=%dms fetch_score=%dms total=%dms q=%s",
                        int((_t_ch - t0) * 1000), int((time.time() - _t_ch) * 1000),
                        int((time.time() - t0) * 1000), q[:18])
        pack = {
            "query": q,
            "query_raw": q_raw,
            "trace_id": trace_id,
            "typo_fixed": typo_applied,
            "expanded": len(expanded_ids),
            "results": results,
            "channels": {name: len(v) for name, v in channels.items()},
            "vec_backend": self.db.vec_backend,
            "took_ms": int((time.time() - t0) * 1000),
        }
        # 2026-12-10（题库线 21af）：补一个「这条问句库里可能没答案」的提示。
        # 体检现场：问「我家狗叫什么名字」，库里只有「邻居的狗」，它照样把邻居那条顶上来，
        # 一句话不说；问「我的车是什么牌子」回的是「买东西的规矩」。检索层永远有 top1，
        # 上层（MCP、页面、别的程序）就没法判断「这是真匹配还是硬凑」。
        # 这里不改名次、不删结果，只多一个顶层字段，让调用方知道该不该说「我不知道」。
        try:
            _sims_all = [float(_r.get("sim") or 0.0) for _r in results[:3]]
            # 2026-12-11（S21f）：档案直查/事实层的条 sim 恒为 0（按属性精确命中，不走向量），
            # 它不该参与「像不像」的平均。现场：问「我住哪个区」，第 1 是档案直查（sim=0）、
            # 第 2 是「住成都郫都红光，家约90平」0.459 → mean3=(0+0.459)/2=0.23 → 判 level2
            # 「库里很可能没有」，而答案就写在卡里。排掉它之后 mean=0.459、level0。
            # 注意：只排「档案/事实层」这一种 0 分条，**不排 fts-only 的 0 分条** ——
            # 后者是「字面像、语义不像」，让它留在平均里压低 mean3 是对的
            # （现场：「继续工作」top=0.465 但 mean3=0.155，靠它才判出 level2）。
            _sims = [float(_r.get("sim") or 0.0) for _r in results[:3]
                     if not (_r.get("profile_direct") or _r.get("profile"))]
            _top_sim = max(_sims) if _sims else 0.0
            _mean3 = (sum(_sims) / len(_sims)) if _sims else 0.0
            _direct_top = bool(results) and bool(results[0].get("profile_direct"))
            # 2026-12-11（S21d）：向量通道整段没给分时，sim=0 不代表「不像」，不许据此喊
            # 「库里很可能没有」。现场：尺子 Q07「WorkBuddy 是什么」gold 就排第 1、融合分 0.569，
            # 但英文专名走的是词面/标题通道，三条结果的 sim 全是 0.0 → confidence 判 level2。
            # 上层只要按这个词拒答，就会把一条正确答案当场拒掉，而且是"最有把握"的那一档。
            # 判据：前 3 条 sim 全为 0 就当"向量信号缺失"，最多只给 level1，并显式标出来。
            _vec_missing = bool(_sims_all) and max(_sims_all) <= 0.0
            _lvl = 0
            # 2026-12-11（题库线 21aj）：改成两级提示，并把「前 3 平均」这条规则收窄。
            # 原因：同一套阈值在两种库上表现相反。实测（74 道题，两种库各测一遍）：
            #   小库（118 条，条条都在讲同一人）真题第 1 名最低 0.336，一刀切 0.45 会误伤 7 道；
            #   大库（9885 条杂物）真题第 1 名最低抬到 0.467，同一阈值一道不误伤。
            #   「前 3 平均<0.45」在小库是大功臣（误标 23→9），到一万条反而把误标从 4 抬到 13
            #   —— 杂物把前 3 平均普遍压低。所以它不能当主判据，只在「第 1 名也不高」时辅助。
            # 两档：
            #   level 2「很可能没有」：第1名<0.45，或（前3均<0.38 且 第1名<0.50）
            #     小库挡 6/12、误标 0/62；大库挡 5/12、误标 1/62（不吵）
            #   level 1「有点勉强」：第1名<0.48，或 前3均<0.44
            #     小库误标 5/62；大库误标 12/62（原来 0.52 时是 9 / 15，太爱喊）
            # 2026-12-11（题库线 21au）把上半段两条线从 0.42 / 0.52 挪到 0.45 / 0.48：
            #   起因是「有点勉强」在不同库上 6/7/9 乱跳、一万条库上 62 道真题里喊了 15 道，
            #   而最贴线的几道离门限只差 0.0006（换个库灌就跨线，等于抛硬币）。
            #   另做 20 道「换个问法」的留出题（不进正式 74 道、不参与指纹）交叉验证：
            #   20 道它全答对，旧线仍对其中 4 道说「有点勉强」，新线降到 3（小库）/ 2（大库）；
            #   8 道库里没有的题识破数 4→5。两个库、两个方向都变好，才定的这组数。
            # weak_match 仍等于「level 2」，老调用方行为不变。
            _weak_at = float(policy.get("weak_match_sim", 0.45) or 0.45)
            _weak_mean = float(policy.get("weak_match_mean_sim", 0.38) or 0.38)
            _weak_cap = float(policy.get("weak_match_sim_cap", 0.50) or 0.50)
            _soft_at = float(policy.get("uncertain_sim", 0.48) or 0.48)
            _soft_mean = float(policy.get("uncertain_mean_sim", 0.44) or 0.44)
            _lvl = 0
            if results:
                if _direct_top:
                    # 结构化事实按问句精确命中 —— 这就是「有把握」，别再说「库里很可能没有」。
                    # 档案直查本身有「问句类型闸」兜着，命中即真命中。
                    _lvl = 0
                else:
                    if (_top_sim < _soft_at) or (_mean3 < _soft_mean):
                        _lvl = 1
                    if not _vec_missing and (
                            _top_sim < _weak_at or (_mean3 < _weak_mean and _top_sim < _weak_cap)):
                        _lvl = 2
            _hints = {
                2: "前几条都不太像这个问句，库里很可能没有；宁可说不知道，别拿最像的那条硬答。",
                1: "最像的那条也不算很贴合，能用，但别当成准话去答。",
                0: "",
            }
            pack["confidence"] = {
                "top_sim": round(_top_sim, 4),
                "top3_mean_sim": round(_mean3, 4),
                "weak_match": _lvl >= 2,
                "weak_level": _lvl,
                "vector_missing": _vec_missing,
                "threshold": _weak_at,
                "mean_threshold": _weak_mean,
                "hint": _hints[_lvl],
            }
        except Exception:
            pass
        # 2026-11-29（原话旁路）：把最近几天原始对话里字面最接近的几句一并带回。
        # 不改 results 的任何名次，只多一个键；上层愿意用就用，不用也不受影响。
        # 触发不设门槛：旁路一旦按"记忆库答得够不够"来开关，就会出现"答得不差但漏了原话"这种最该补的情况被跳过。
        # 2026-12-11：推进语（「按待办清单继续优化」）不跑原话旁路。
        # 旁路是"字面最像的原话"，而这类话字面必然撞上大量「继续做××」的流水条，
        # 实测召回 3 条全无关（"继续工作""按待办表继续"），纯噪音。改判条件只有这一条，
        # 其余问句照旧不设门槛。
        # 2026-12-11（修）：这行原来直接读 search() 里的 low_info_q，跨函数拿不到，
        # 只要 policy 没关 raw_echo 就 NameError → 整个 /v1/search 500（旧库全是这样）。
        # 在这里按同一个判据就地重算，纯函数、无副作用。
        _low_info_q = is_continuation_query(q)
        if _truthy(policy.get("raw_echo", True)) and not _low_info_q:
            pack["raw_echo"] = self._raw_echo(q, limit=int(policy.get("raw_echo_n", 3) or 3))
        return pack

    def recall(
        self,
        text: str = "",
        *,
        mode: str = "turn",
        client: str = "",
        limit: int = 2,
        min_sim: float = 0.45,
        k: int = 10,
    ) -> dict[str, Any]:
        """把"取句→检索→阈值→折叠→渲染"收到服务端一处，客户端只注入 text。

        mode=open：开场包（铁律/高重要度 + 最近写入）
        mode=turn：本轮提示（按传入句检索，只出当前生效版，历史版已被 _where 排除）
        """
        items: list[dict[str, Any]] = []
        _conf: dict[str, Any] | None = None
        _seen: set[str] = set()

        def _add(row, sim: float | None = None, full: bool = False):
            d = dict(row)
            # 2026-12-11（S21i）：同一条不许进两次。
            # 起因：开场包是三段查询（非 ops 高重要度 / ops 高重要度 / 最近写入），
            # 一条既 pinned 又是最近写入的条目会在前两段和第三段重复出现 ——
            # `limit` 是**每段**的上限，不是总数上限，重复还会把总数顶出去。
            # 实测现在这 12 条正好没撞上，但「豆包每日记忆」这类日记只要哪天被 pin
            # 就会撞。turn 分支的 results 本身已去重，这里加一层也不会误伤。
            _mid = str(d.get("id") or "")
            if _mid:
                if _mid in _seen:
                    return
                _seen.add(_mid)
            items.append({
                "id": d["id"],
                "kind": d.get("kind", ""),
                "scope": d.get("scope", ""),
                "title": d.get("title", ""),
                # 2026-11-27（C03）：原话优先——判官改写前的 meta.raw 才是主人自己说的话。
                # 仍走同一个 snippet（60 字）截断，长度上限一点没涨。
                # 2026-12-04：full=True 走原文不截断，只给档案直查条用——那是精确答案，
                # 截到 60 字会把值切掉（「用户·数学作业 每天 20 道 50 以内加减法…」）。
                "snippet": (d.get("raw") or d.get("content", "")) if full
                           else self.snippet(d.get("raw") or d.get("content", "")),
                "source": d.get("source", ""),
                "importance": round(float(d.get("importance") or 0), 2),
                "sim": None if sim is None else round(float(sim), 3),
            })

        if mode == "open":
            # 2026-12-11（S21h）：开场包两处修，起因是实测 mode=open 拿到的 12 条里
            # 6 条是当天的工程日志（「kind 分档」「vis 闸门根治」「高频打接口是回放端」），
            # 而"主人是谁、家里什么设备、铁律"只占了一半。
            #
            # ① 第一段加了 created_at DESC, id 作次级键。这一段候选有 1018 条
            #    （pinned=1 或 importance>=0.68），其中 importance=1.00 的并列一大片，
            #    原来只有 `pinned DESC, importance DESC` 两级 —— 并列行的顺序由 SQLite
            #    返回顺序决定，**同样一个库、同样一个查询，两次开新会话可能给出不同开场包**。
            # ② 第二段（"最近写入"）排除 insight/lesson/conclusion：这三类是"我自己分析
            #    出来的结论"，不是主人的世界状态。它们量大（insight 一项就 697 条 active），
            #    按 created_at DESC 一取就把最近的事全占了。排除后这一段回到
            #    "最近发生的真事"（fact / diary / decision / event / note / rule）。
            #    pinned 的画像类 insight 不受影响 —— 它们在①段里。
            # ③（实测第二版又暴露的）把 ops 域从①段的"优先位"里挪下来：我把自己那套
            #    记忆库治理规则全设成 pinned=1、importance=1.00，于是开场包前 6 条变成
            #    「上线流程已脚本化」「仓库结构」「提交顺序」「改动闸门」—— 一个刚开的
            #    聊天会话拿到的第一屏是记忆库运维手册。改成 4 条非 ops（身份/家当/偏好/
            #    铁律）+ 2 条 ops（关键运维铁律，工作会话仍看得到），份量按 limit 的比例算。
            # ⑤（第三版仍不对，才看清根因）只把 ops 排后面不够：库里工程域不止 ops ——
            #    `mnemo`（记忆库自身）、`sys`、`legacy-meow`（magpie/DSH）同样是施工记录。
            #    而真正该开场就说的东西都在 `owner`（人和家当）、`infra`（NAS/PC/端口）、
            #    `default` 上。所以第一段改成按域优先级排：owner → family → default → infra →
            #    其它，工程域自然沉底；第二段（最近事）直接把工程域排除。
            _OPEN_SCOPE_ORDER = (
                "CASE scope WHEN 'owner' THEN 0 WHEN 'family' THEN 1 WHEN 'default' THEN 2 "
                "WHEN 'infra' THEN 3 ELSE 4 END"
            )
            _open_live = 0
            _n_own = max(1, int(round(limit * 0.66)))
            _n_ops = max(0, limit - _n_own)
            for _sc, _lim in ((None, _n_own), ("ops", _n_ops)):
                if _lim <= 0:
                    continue
                _sw = "AND scope != 'ops' " if _sc is None else "AND scope = 'ops' "
                # 注意：不能写成 ORDER BY '0' —— SQLite 会把纯数字当成"第 N 列"，
                # 报 "1st ORDER BY term out of range"。这里的空串是有意的可拼接片段。
                _ord = (_OPEN_SCOPE_ORDER + ", ") if _sc is None else ""
                rows = self.db.q(
                    "SELECT id, kind, scope, title, content, source, importance FROM memory "
                    "WHERE state='active' AND (pinned=1 OR importance>=?) " + _sw +
                    "ORDER BY " + _ord + "pinned DESC, importance DESC, created_at DESC, id "
                    "LIMIT ?",
                    (max(0.7, self.s.immunity_importance - 0.12), _lim),
                )
                for r in rows:
                    _add(r)
            for r in self.db.q(
                "SELECT id, kind, scope, title, content, source, importance FROM memory "
                "WHERE state='active' "
                "AND scope NOT LIKE 'ops%' "
                "AND scope NOT IN ('mnemo','sys','legacy-meow') "
                "AND kind NOT IN ('insight','lesson','conclusion') "
                "ORDER BY created_at DESC, id LIMIT ?",
                (limit,),
            ):
                _add(r)
        elif text.strip():
            # 2026-12-01：这里显式 trace=False / client=client。
            # 1) trace=False：recall 自己下面会写一条带 client 的轨迹，内部这次检索再写就是重复记账，
            #    而且它拿不到 client，会写出一条 client 为空的轨迹（实测 22:21:46 就有一条
            #    items=10、client='' 的），把护栏的客户端隔离打穿。
            # 2) 注意 trace 参数此前形同虚设：函数体里有个同名局部字典 chan_trace，
            #    原变量名遮住了参数，导致传 False 也照样写。已改名。
            res = self.search(text, k=k, touch=False, include_raw=True, trace=False,
                              client=client, with_profile=True)
            if isinstance(res, dict):
                _conf = res.get("confidence") or None
            for _rank, it in enumerate(res.get("results") or res.get("items") or []):
                sim = it.get("sim")
                sim = 0.0 if sim is None else float(sim)
                facts = it.get("profile_facts") or []
                direct = bool(it.get("profile_direct"))
                # 事实层顶上来的条目 sim 天然是 0（它是按属性精确命中，不是语义相近），
                # 不能拿 min_sim 把它筛掉；命中事实本身就是要注入的信息。
                # 2026-12-04：档案直查条同理（sim=0.0，按问句精确匹配），且它必须原文不截断。
                # 2026-12-11（S21e）：**排序第 1 永远放行**。起因：40 题 P20「光猫换成什么了」
                # 在 /v1/search 里 gold 就排第 1（融合分 0.734，第 2 名只有 0.254），
                # 可它的向量 sim 是 0.4497，差 0.0003 被 min_sim=0.45 卡掉 —— 用户那头
                # 一条都拿不到；同一次查询里 sim=0.4555 的「印象·Luna」反而通过了。
                # 阈值卡在 4 位小数上，用"正确/无关"来解释就是笑话。
                # 语义上 recall 本来就是"每轮至少给一条最像的"，top1 不该被阈值清空；
                # 其余名次照旧按 min_sim 过滤，噪声不会因此变多。
                _force = _rank == 0
                if not _force and not facts and not direct and sim < min_sim:
                    continue
                _add(
                    {
                        "id": it["id"], "kind": it.get("kind", ""), "scope": it.get("scope", ""),
                        "title": it.get("title", ""), "content": it.get("content", ""),
                        "source": it.get("source", ""), "importance": it.get("importance", 0),
                        "raw": it.get("raw"),  # 2026-11-27（C03）：原话优先
                    },
                    sim,
                    full=direct,
                )
                if _force and sim < min_sim and not facts and not direct:
                    items[-1]["sim_forced"] = True
                if facts:
                    items[-1]["snippet"] = "；".join(facts) + "｜" + items[-1]["snippet"]
                    items[-1]["profile"] = True
                if len(items) >= limit:
                    break

        pending = self.db.q1("SELECT count(*) AS n FROM conflict WHERE status='pending'")["n"]
        shadow_24h = self.db.q1(
            "SELECT count(*) AS n FROM conflict WHERE status='shadow' AND ts >= ?",
            (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 86400)),),
        )["n"]
        # 2026-12-01：text 里必须带可回填的 id。实测此前 text 只有 kind/snippet/source，
        # 模型看不到 id 就永远没法调 memory_feedback —— 反馈闭环断在第一环。
        # 给后 8 位：完整 20 位太占字数且模型容易抄错；护栏本身限定在最近 50 条召回内，
        # 后缀唯一匹配足够（见 feedback_guarded）。
        lines = [
            "- 【%s】%s（来源 %s%s）"
            % (x["kind"], x["snippet"], x["source"],
               (" ·#" + str(x["id"])[-8:]) if x["id"] else "")
            for x in items
        ]
        if items:
            lines.append(
                "（用户明确认可或否定上面某条时，用它的 #8位号 调 memory_feedback，evidence 填用户原话）"
            )
        if pending:
            lines.append(f"- ⚠️ 有 {pending} 条记忆冲突待裁决")
        if shadow_24h:
            lines.append(f"- ⚠️ 过去 24 小时影子判定 {shadow_24h} 条，待抽样复核")
        # 反馈闭环：落 trace 才能算"注入被引用率"。写入很小（一行 INSERT），
        # 需要极致读性能时可 PUT /v1/policy/feedback.trace?value=off 关掉。
        trace_id = ""
        if items:
            try:
                if str(self.db.policy().get("feedback.trace", "on")).lower() != "off":
                    # 2026-12-04：档案直查条 id 为空（它不是记忆库里的条目），
                    # 写进 trace 会产生空 id，feedback 护栏对不上。只记真实条目。
                    _ti = [x for x in items if x.get("id")] or items
                    trace_id = self._record_trace(mode, client, text, _ti, conf=_conf)
            except Exception:  # 观测失败不能拖垮召回
                log.warning("record recall trace failed", exc_info=True)
        return {
            "mode": mode,
            "client": client,
            "count": len(items),
            "items": items,
            # 2026-12-11（S21f）：把 search 算好的 confidence 一并透出来。
            # 不这样做的话，「这条问句库里可能没答案」只有 /v1/search 的调用方能看见，
            # 而真正每轮注入的做法（recall）反而看不到 —— 上层想在真实口判断"该不该说
            # 不知道"，只能去调 /v1/search，等于绕开自己正在用的入口。
            "confidence": _conf,
            "pending_conflicts": pending,
            "shadow_24h": shadow_24h,
            "text": "\n".join(lines),
            "trace_id": trace_id,
        }
    def _where(
        self,
        *,
        scope: str | None = None,
        scopes: list[str] | None = None,
        kinds: list[str] | None = None,
        state: str | None = None,
        include_archived: bool = False,
        include_superseded: bool = False,
        as_of: str | None = None,
        include_ext: bool = True,
        include_ops: bool = False,
    ) -> tuple[str, list[Any]]:
        clauses = ["state != 'deleted'"]
        params: list[Any] = []
        if scopes:
            # 2026-12-03（分域注入）：按"可见域白名单"检索，给群聊用。
            # 白名单优先于单域：传了 scopes 就不再按 scope 单值过滤。
            # 空列表按"不传"处理（不写 IN ()，那是语法错）。
            clauses.append("scope IN (%s)" % ",".join("?" * len(scopes)))
            params += list(scopes)
        elif scope:
            clauses.append("scope = ?")
            params.append(scope)
        else:
            # 短记忆分区不参与默认检索（2026-11-27）：
            # 短区数据写在 scope='short' 下，只有显式传 scope='short' 才查得到。
            # 库里当前 short 条数为 0，所以这句对现有检索结果完全等价。
            #
            # 基准语料同样不参与默认检索（2026-12-03）：
            # bench:<名字>:<样本> 是离线评测灌进来的公开数据（LoCoMo 等）。
            # 一旦给它们算了向量，中文问句会把这些别人家的对话当成"用户的记忆"召回，
            # 实测把 63 题尺子的 Q55、N05、N07 挤出前 8（100% → 95.2%）。
            # 评测脚本一律显式传 scope='bench:...'，走上面的 elif 分支，不受这条影响。
            # 注意：这里不能出现 % 字符。下游 _fetch_rows 用 % 格式化拼 SQL，
            # 任何裸 % 都会被当成格式符炸掉（unsupported format character）。
            # 所以用 GLOB 配 * 通配，不用 LIKE。
            #
            # 运维日志也不进默认检索（2026-12-04）：
            # ops:<系统名> 放的是这套系统自己的工作产物 —— CONFIG-LOCK 配置登记、
            # 协作板、W1-# 各轮记录。它们不是「关于主人的记忆」。
            # 实测问「我多重」，inject 第 3 条给的是 CONFIG-LOCK（1/17），
            # 分数 0.132 刚过门槛，把 ext:edgeever 唯一的笔记额度占掉了（inject.py NOTE_CAP=1）；
            # 补块后它一家就有 638 个块躺在同一个池子里，污染面只会更大。
            # 63 题 gold 指向运维文档的有 0 条，排除不影响任何尺子。
            _base = "scope != 'short' AND scope NOT GLOB 'bench:*' AND scope != 'bench'"
            if include_ops:
                _base += " AND (scope NOT GLOB 'ops:*' OR scope GLOB 'ops:mnemo')"
            else:
                _base += " AND scope NOT GLOB 'ops:*'"
            clauses.append(_base)
            # 外挂笔记块默认不进检索（2026-12-05 W3/B-223，W2 拍板"默认排除+显式开关"）：
            # 实测 12 个私人口语问句 × k=8，96 个槽位里 32 个被 ext:* 占掉（33.3%），
            # 「我抽烟多少年」更到 75% —— 主人每三个答案槽就有一个被技术文档顶掉。
            # 惩罚系数治不了"占名额"，降权只是让它排第 6 而不是第 2，所以改成整段排除，
            # 要笔记的调用方显式传 include_ext=true（/v1/search、/v1/inject 都有这个开关）。
            # 只在这个"不限域"的分支里排除：显式传 scope='ext:xxx' 的调用方照旧查得到。
            if not include_ext:
                clauses.append("scope NOT GLOB 'ext:*'")
        if kinds:
            clauses.append("kind IN (%s)" % ",".join("?" * len(kinds)))
            params += kinds
        # 2026-12-03（半双时态）：给定时间点就回看"那一刻有效"的记忆。
        # 与默认检索的区别有三处：
        #   ① 不再看 superseded_by，改看 valid_to —— 当时有效的条哪怕现在已被取代也要出来；
        #   ② 放开 state 过滤到 superseded/archived，否则历史版本永远查不到；
        #   ③ 要求 valid_from <= as_of，避免把"后来才写进去的"当成"当时就知道的"。
        # as_of 为空时行为与改造前完全一致。
        if as_of:
            _as = str(as_of).strip()
            clauses.append("COALESCE(valid_from,'') != '' AND valid_from <= ?")
            params.append(_as)
            clauses.append("(COALESCE(valid_to,'') = '' OR valid_to > ?)")
            params.append(_as)
            if state:
                clauses.append("state = ?")
                params.append(state)
            else:
                clauses.append("state IN ('active','cold','superseded','archived')")
            return " AND ".join(clauses), params
        if state:
            clauses.append("state = ?")
            params.append(state)
        elif not include_archived:
            clauses.append("state IN ('active','cold')")
        if not include_superseded:
            clauses.append("superseded_by IS NULL")
            # 2026-12-01（本轮）：试过在这里加 "(consolidated_into IS NULL OR consolidated_into='')"，
            # 想让"已合并条"不再占检索位（growth.py 注释里的设计本意）。实测**灾难性**：
            # 尺子 60/63 → 33/63，12 条口语问法 12→0。原因：全库 477 条 active 带着
            # consolidated_into（占 active 66%），它们不是重复旧版，而是答案主体本身——
            # 历史上 growth.consolidate 只写了这个字段，没同时标 superseded_by/改 state，
            # 等于"半合并"。字段在库里不可信，不能拿它做检索过滤。
            # 已回退。要动就先逐条核对合并目标是否真含原意，别拿字段当语义。
        return " AND ".join(clauses), params
    def _profile_prepend(self, results: list[dict[str, Any]], query: str, k: int,
                         policy: dict[str, Any] | None = None,
                         where: str = "", params: list[Any] | None = None) -> list[dict[str, Any]]:
        """事实层命中时，把事实的来源记忆顶到结果头部（最多 2 条）。

        为什么不直接返回 profile 行：调用方（插件/上下文装配）需要的是可读记忆，
        而"这条事实从哪来"本身就是召回线索——画像/方案长条目靠一条精确事实被捞回来。

        置顶是"最贵的位置"，只给可信事实：手工录入，或置信度 ≥ profile.prepend_min_conf。
        自动抽取默认 0.75，不参与置顶（仍可被常规检索召回），否则一条
        `Magpie 本机网关·端口 3425` 就能把正确答案顶出前 8（2026-11-24 实测）。
        """
        policy = policy or {}
        # 2026-12-01（本轮）：门槛分两级，原 policy 的 profile.prepend_min_conf=0.85
        # 只留给"手工录入"，自动抽取的一律要求 strong_conf（默认 0.70）+ 强命中。
        # 表里那个 0.85 仍保留（不当成死配置，见 _invariants 的说明），但不再是唯一门槛。
        # 2026-12-01（本轮）：门槛改成分级，不再一刀切 0.85。
        # 起因实测：问「我显卡什么型号」「电脑内存多大」「显示器什么型号」，档案层都能
        # 精确命中（主体+属性双命中 = 6.5 分，全场最高），但自动抽取的 conf=0.75 < 0.85
        # 被挡在门外，于是首条退化成「画像｜人物与生活基本面」——答非所问。
        # 一刀切挡的是"泛词撞上"（Magpie 本机网关·端口 3425 = 主体 3.0 + 通用属性 1.8 = 4.8），
        # 那种确实该挡。所以按强度分层：5.5 以上（主体精确 ≥2.0 + 非泛属性精确 3.5）才算
        # "这条事实说的就是你要问的那件事"，此时 conf 0.70 就够；其余仍要 0.85。
        strong_conf = float(policy.get("profile.prepend_min_conf_strong", 0.70) or 0.70)
        # 2026-12-01（本轮修正）：5.5 硬门槛单独用是错的，实测代价很大——
        # 旧代码 + w5 权重：尺子 60/63、硬件问法 7/11、第一人称 6/8；
        # 加了 5.5 硬门槛之后：硬件问法 11/11（赚 4），尺子 54/63（亏 6）、
        # 第一人称 8 句全"无"（亏 6）。净亏。
        # 原因是这个门槛把两种完全不同的情况混成一种：
        #   a) 弱命中 + 高置信（0.90+ 的手工事实，如「用户·身体」「用户·职业」）——
        #      分低只是因为"我"作主体只值 0.5，事实本身是准的，不该挡；
        #   b) 弱命中 + 低置信（0.75~0.80 的自动抽取，如「Magpie·端口 3425」）——
        #      这才是"问显示器答端口"的真凶，必须挡。
        # 所以改成并集：强命中（≥5.5）且 conf≥0.70，或者 conf 直接 ≥ 原 policy 门槛 0.85。
        # 手工豁免仍取消（62 条 manual 里 15 条 conf 0.80 是自动抽的噪声），只认置信度。
        min_conf = float(policy.get("profile.prepend_min_conf", 0.85) or 0.85)
        # 2026-12-07（T-280）：置顶前先过「主体闸」——事实的主体得真是问句里在问的东西。
        # 起因：问「DSH 路由选模型的规矩」，档案 lookup 命中了「用户｜写进记忆」「用户｜后台任务」，
        # 两条无关记忆被 top×1.05 顶到第 1、第 2，真正的「DSH 路由组链原则」压到第 3（0.581 对 0.61）。
        # 判据就是问一句「你说的这条，主体对得上吗」。1＝开，0＝关。
        _subj_gate = float(policy.get("profile.subject_gate", 1.0) or 0.0) > 0.0
        # 2026-12-07（T-280）：问句认得出「在问哪个属性」时，只置顶那个属性的事实。
        _attr_gate = float(policy.get("profile.attr_gate", 1.0) or 0.0) > 0.0
        _asked = asked_attrs(query) if _attr_gate else set()
        facts = mprofile.lookup(self.db, query, limit=6)
        # 2026-12-07（T-284）：口语线索词在档案行里根本没有字面（「嘴巴干」对不上属性名「身体」），
        # lookup 靠字面+语义分找不到，卡片永远不出。这里按「问句认出来的属性」再查一遍表，
        # 补进去（不覆盖 lookup 的结果——lookup 非空但它捞的是别的主体时也要补）。
        if _asked:
            try:
                _names = sorted(_asked)
                _ph2 = ",".join("?" * len(_names))
                _rows2 = self.db.q(
                    f"SELECT * FROM profile WHERE COALESCE(valid_to,'')='' "
                    f"AND (attr IN ({_ph2}) OR attr_key IN ({_ph2}))",
                    _names + _names,
                )
                _have = {str(f.get("id") or "") for f in facts}
                for _r in _rows2:
                    if str(_r["id"]) in _have:
                        continue
                    _d = dict(_r)
                    _d["_score"] = 4.2
                    _d["line"] = "%s · %s %s%s（%s 记录）" % (
                        _d.get("subject") or "", _d.get("attr") or "", _d.get("value") or "",
                        (" " + str(_d.get("unit"))) if _d.get("unit") else "",
                        str(_d.get("updated_at") or _d.get("created_at") or "")[:10],
                    )
                    facts.append(_d)
            except Exception as exc:  # noqa: BLE001
                log.warning("profile attr fallback failed: %s", exc)
        if not facts:
            return results
        lines: dict[str, list[str]] = {}
        order: list[str] = []
        for f in facts:
            if _subj_gate and not subject_in_query(f.get("subject") or "", query):
                # 2026-12-07（T-284）：问的是「身体/症状」这类只可能指主人的属性时，
                # 句子里没写「我」也放行。起因：「早上起来嘴巴干」不会有主语，
                # 于是「用户·身体（含晨起口干口苦）」这张卡永远不出，第 1 名退化成画像条。
                _implied_self = bool(_asked & SELF_IMPLIED_ATTRS) and normalize(f.get("subject") or "") in SELF_SUBJECTS
                if not _implied_self:
                    continue
            # 2026-12-07（T-283）：清单类属性（问题/备注/情况）不是能回答主语的「值」。
            _ak = normalize(str(f.get("attr") or ""))
            if _ak in PROFILE_NO_ANSWER_ATTRS:
                continue
            if _asked and not attr_in_query(str(f.get("attr") or ""), query, _asked):
                # 2026-12-07（T-283）：问句问的就是这个主体本身时，主体的每条事实都算相关。
                # 实测「电脑什么显卡」：属性闸认出的「显卡」和行的属性「显存」对不上，
                # 整片被丢，第 1 名退化成「成长日记 2026-11-25」（0.19）。
                # 显卡既是主体也是口语，这种放行只对付得上的主体生效，不会放泛属性进来。
                _sq = normalize(f.get("subject") or "")
                if not (_sq and any(normalize(a) == _sq for a in _asked)):
                    continue
            score = float(f.get("_score") or 0.0)
            conf = float(f.get("confidence") or 0.0)
            # 置顶资格：强命中（主体+属性都精确）且 conf 够，或 conf 本来就高。
            if not ((score >= 5.5 and conf >= strong_conf) or conf >= min_conf):
                continue
            # 2026-12-07（T-282）：问句里认不出属性时，光靠置信度不够，得有命中强度。
            # 起因：抽 150 条记忆拿标题当问句，17 条被「档案直查」卡顶掉，卡片内容
            # 是「写进记忆 / 后台任务 / 只读门 / 小游戏 / 外网」五条互不相干的事实——
            # 它们对任何问句都算 score 3.0~3.5（「用户」作主体只值 0.5 + 泛属性），
            # 但 conf 0.92 ≥ 0.85 就全过了闸。真正相关的（NAS 型号 5.85、体重 4.35）分更高。
            # 所以：没属性线索时，低于 4.0 的一条都不置顶（4.0 是「体重」那一档的下沿）。
            if not _asked and score < float(policy.get("profile.prepend_min_score_noattr", 4.0) or 0.0):
                continue
            sid = (f.get("source_id") or "").strip()
            if not sid:
                continue
            # 事实可能来自分块：分块只是长文的一段，置顶要给整篇（否则 top1 是"某篇·第1段"）
            sid = self._chunk_parent_id(sid) or sid
            if sid not in lines:
                order.append(sid)
                lines[sid] = []
            lines[sid].append(f.get("line") or "")
        if not order:
            return results
        by_id = {r["id"]: r for r in results}
        top = max((float(r.get("score") or 0.0) for r in results), default=0.0)
        head: list[dict[str, Any]] = []
        keep: list[dict[str, Any]] = []
        targets = order[:2]
        missing = [i for i in targets if i not in by_id]
        # 2026-12-01（本轮）：原来这里传的是 "1=1"，等于对 state 零过滤。
        # 后果实测：一条 archived / deleted 的记忆，只要它的档案事实还能被 lookup 命中，
        # 就会被硬拉回结果、拿 top*1.05 的分、直接坐第 1 名——归档和删除双双失效
        # （拿小游戏那条验证：state=archived、sim=0.0、score 最高、trace={"profile":1}）。
        # 档案线是"派生索引"，不能反过来复活被废弃的源记忆。
        # 2026-12-03（分域注入）：这里原来写死 "state IN ('active','cold')"，对 scope 零过滤。
        # 后果实测：群聊白名单已经把 owner/persona 挡在检索外，但画像事实层照样能把
        # 「我的微信号和手机号」的源条按 top*1.05 拉回第 1 名——白名单等于被绕过。
        # 改成沿用调用方的 where/params：检索看不见的域，置顶也拿不到。
        rows = ({r["id"]: r for r in self._fetch_rows(
                    missing, where or "state IN ('active','cold')", params or [])}
                if missing else {})
        for idx, mid in enumerate(targets):
            # 2026-12-10（S13）：置顶前的最后一道主体闸。
            # 病灶实测：「存文件那台机器的内存多大」——档案层拿「PC · 内存 16 GB」这条事实，
            # 把 PC 硬件基线按 top×1.05 抬到第 1，真答案「NAS 硬件规格」（向量 5、字面 1、
            # kw/term 覆盖双双 1.00）被压在 0.65。主体闸在上面那道循环里没拦住（原因未清），
            # 所以在真正加分的地方补一道：事实行的主体必须能在问句里找到（含别名）。
            # 关掉：policy.profile.head_subject_gate=0。
            if float(policy.get("profile.head_subject_gate", 1.0) or 0.0) > 0.0:
                _fl = lines.get(mid) or []
                _subs = [str(x).split("·")[0].strip() for x in _fl if "·" in str(x)]
                if _subs and not any(subject_in_query(s, query) for s in _subs):
                    # 补丁（S13）：身体/症状类问句本来就不带主语（"早上起来嘴巴干"），
                    # 不能因此把「用户·身体」这条事实挡在门外——实测 Q20 就是这么退到第 2 的。
                    _asked2 = asked_attrs(query)
                    _self_ok = bool(_asked2 & SELF_IMPLIED_ATTRS) and any(
                        normalize(s) in SELF_SUBJECTS for s in _subs)
                    if not _self_ok:
                        continue
            item = by_id.get(mid)
            if item is None:
                row = rows.get(mid)
                if row is None:
                    continue
                # 2026-12-06（T-198）：事件流水不当答案置顶。实测「记忆库怎么备份的」
                # 「记忆库备份怎么恢复」两条问句的第 1 名都是同一条 event
                # 「画像事实核实与清理（2026-11-25）」——sim=0、正文跟备份没关系，
                # 只因为它是某条档案事实的源条就被 top*1.05 硬坐第 1，
                # 把真正的「备份口径」rule 压到第 2、把运维经验条挤到第 3 之后。
                # 流水是"哪天干了什么"，不是"这事怎么办"，不该占最贵的位置。
                if str(row["kind"] or "") == "event":
                    continue
                item = {
                    "id": mid,
                    "kind": row["kind"],
                    "scope": row["scope"],
                    "title": row["title"],
                    "content": row["content"],
                    "tags": _to_dict(row)["tags"],
                    "source": row["source"],
                    "importance": round(float(row["importance"]), 3),
                    "retention": round(float(row["retention"] or 1.0), 3),
                    "state": row["state"],
                    "created_at": row["created_at"],
                    "last_access_at": row["last_access_at"],
                    "sim": 0.0,
                }
            else:
                item = dict(item)  # 已在结果里也要抬到头部（原来只贴 facts，rank 4 永远进不了 top3）
            # 已在结果里的 event 同样不许被抬到头部（实测就是这条路：那条 event 本来
            # 自然排第 2，档案置顶把它按到第 1）。
            if str(item.get("kind") or "") == "event":
                continue
            # 2026-12-07（T-279 b）：标题挂「（已修）」的结案病例条不许被置顶。
            # 起因：问「只读门是哪个端口」，第 1 名是「只读门的健康探针探错了端口（已修）」，
            # 分正好是正确条的 1.05 倍（0.861 = 0.82×1.05）——这分不是检索打的，是它作为
            # 某条档案事实的源条被抬到头部时按 top×1.05 重算的，所以按 kind 打折、
            # 按标题打折全都不动分，只有在这一层能拦住。
            # 只拦这一类：试过"自己分不到 top 九成就不抬"，硬件那批题当场全退（R@1 0.861→0.819），
            # 因为它们的答案正是靠置顶抬上来的。病例条是"过去出过错"，不属于这类。
            if (mid in by_id) and INCIDENT_TITLE_RE.search(str(item.get("title") or "")):
                continue
            # 2026-12-07（T-285）：问「什么时候/最近一次」时，若检索里已经有一条标题
            # 明确写着「最近一次/心跳/上次」（＝它就是直接记着那个时间的那条），
            # 就不许把「备份方案/总纲」这类源条按 top×1.05 抬到它头上。
            # 实测「记忆库最近一次备份成功是什么时候」：总纲作为卡片源条被抬成
            # top×1.05 的 0.315，永远压着真心跳条的 0.300，且抬得越高心跳越抬不动。
            if WHEN_Q_RE.search(normalize(query or "")) and not WHEN_TITLE_STRONG_RE.search(str(item.get("title") or "")):
                if any(WHEN_TITLE_STRONG_RE.search(str(_x.get("title") or "")) for _x in results):
                    continue
            item["score"] = round(top * 1.05 + 0.0001 * (len(targets) - idx), 6)
            item["trace"] = dict(item.get("trace") or {})
            item["trace"]["profile"] = 1
            item["profile_facts"] = lines.get(mid, [])
            head.append(item)
        for r in results:
            if r["id"] not in {h["id"] for h in head}:
                keep.append(r)
        # 2026-12-05（操作型问句降权）：档案置顶默认拿 top*1.05 硬坐第 1，
        # 遇到「怎么改/在哪改」这类问法时会把「口径卡」顶到第 2（实测两例：
        # 「人格卡要怎么改才不会出错」「magpie 的模型和路由配置应该在哪改」，
        # 档案命中的都是同一件事的“信息卡”，不是“走法卡”）。
        # 规则收得很窄：问句带操作词 + 常规检索第一名本身是 rule/procedure 且分差在 20% 内，
        # 才把档案条压到它下面；其余情况维持原状（档案该赢的时候仍赢）。
        if head and keep and str(policy.get("profile.howto_demote", "on")).strip().lower() not in {"off", "0", "false", "no", ""}:
            _howto = re.search(u"怎么|怎样|咋|如何|在哪|哪里|哪儿改|怎么办|步骤|流程|走法", query or "") is not None
            # 2026-12-06（T-198）：原来只看 keep[0]，运维直通把一个 insight 插到 keep 首位
            # 后，这条降权就整段失效（实测「记忆库怎么备份的」：keep[0] 从 rule 变成
            # 「库容量」insight，档案条于是重新坐上第 1）。改成找 keep 里最好的
            # rule/procedure 来比，没有就退回 keep[0]，语义与原来一致。
            _best = next((x for x in keep if str(x.get("kind") or "") in ("rule", "procedure")), keep[0])
            _bs = float(_best.get("score") or 0.0)
            _hs = float(head[0].get("score") or 0.0)
            if _howto and str(_best.get("kind") or "") in ("rule", "procedure") and _bs >= 0.8 * _hs:
                _cap = round(_bs * 0.99, 6)
                for _h in head:
                    if float(_h.get("score") or 0.0) > _cap:
                        _h["score"] = _cap
                        _h["trace"] = dict(_h.get("trace") or {})
                        _h["trace"]["profile_demoted"] = 1
                _merged = head + keep
                _merged.sort(key=lambda x: float(x.get("score") or 0.0), reverse=True)
                # S1-2026-12-10：不要在这里截到 k。上游只给了 k*3，这里截到 k 之后，
                # 出口闸再把不可见的档案条剔掉，最终就只剩 k-2 条（实测 HTTP 只回 2 条、
                # 正确答案直接掉出前五）。最终截断在 _search_finalize 末尾的 results[:k]。
                return _merged
        return head + keep
    def _chunk_parent_promote(self, results: list[dict[str, Any]], k: int,
                              policy: dict[str, Any] | None = None,
                              where: str = "", params: list[Any] | None = None) -> list[dict[str, Any]]:
        """doc_chunk 进结果时，整篇文档只占一个槽位：父条 + 命中最好那段的原文。

        只用"插入父条"是不够的：一篇 7000 字长文切 20 块，只要话题相关就有十几块一起进
        top8，把真正的事实条、画像条全挤出去（实测 v2 fact 档从 15/15 掉到 10/15）。
        所以这里按父条聚合：同一篇只留最匹配的一块，用父条占位，块原文附在正文里；
        并且整轮里最多留 chunk_parent_cap 篇（默认 2），其余块直接丢，防止长文库自相挤占。
        """
        policy = policy or {}
        best: dict[str, tuple[int, dict[str, Any]]] = {}
        for idx, item in enumerate(results):
            if item.get("kind") != "doc_chunk":
                continue
            pid = self._chunk_parent_id(item["id"])
            if not pid:
                continue
            item["parent_id"] = pid
            if pid not in best:
                best[pid] = (idx, item)
        if not best:
            return results
        cap = max(1, int(policy.get("chunk_parent_cap", 2) or 2))
        if len(best) > cap:
            keep = sorted(best.items(), key=lambda kv: kv[1][0])[:cap]
            best = dict(keep)
        by_id = {r["id"]: r for r in results}
        emit_at: dict[str, int] = {}
        for pid, (idx, _chunk) in best.items():
            if pid in by_id:
                emit_at[pid] = min(idx, next(i for i, r in enumerate(results) if r["id"] == pid))
            else:
                emit_at[pid] = idx
        missing = [p for p in best if p not in by_id]
        # 2026-12-01（本轮）：同 _profile_prepend，这里原来也是 "1=1"。
        # 父条被删了、子块还活着时，会把 deleted 的父条整篇拉上来当答案
        # （实测 Q19/Q30/Q34/Q38/Q85 五个题位都出现 deleted 父条，trace=parent_of_chunk）。
        # 2026-12-03（分域注入）：同 _profile_prepend，改成沿用调用方的 where/params，
        # 免得"块在白名单里、父条在私域"时把父条整篇拉出来。
        fetched = ({r["id"]: r for r in self._fetch_rows(
                        missing, where or "state IN ('active','cold')", params or [])}
                   if missing else {})
        out: list[dict[str, Any]] = []
        done: set[str] = set()
        for idx, item in enumerate(results):
            mid = item["id"]
            pid = item.get("parent_id") if item.get("kind") == "doc_chunk" else mid
            if pid in emit_at:
                if pid in done:
                    continue
                if emit_at[pid] != idx:
                    continue
                row = by_id.get(pid) or fetched.get(pid)
                if row is None:
                    out.append(item)
                    continue
                chunk = best[pid][1]
                parent_item = dict(row) if pid in by_id else {
                    "id": pid, "kind": row["kind"], "scope": row["scope"],
                    "title": row["title"], "content": row["content"],
                    "tags": _to_dict(row)["tags"], "source": row["source"],
                    "importance": round(float(row["importance"]), 3),
                    "retention": round(float(row["retention"] or 1.0), 3),
                    "state": row["state"], "created_at": row["created_at"],
                    "last_access_at": row["last_access_at"], "sim": 0.0,
                }
                # 2026-12-11（T39）：父条自己也被直接命中时，不能拿块的分把它盖掉。
                # 病灶：这一行原来是无条件覆盖 `parent_item["score"] = chunk.score`。
                # 于是"整篇文档直接排在向量/字面/重要度好几条通道上、融合分 0.5673"的条，
                # 只要它顺带有一块进了候选，就会被折成块的分（实测 0.1158）；再被后面
                # echo/scene/owner 三段降权的排序一滚，直接从第 1 掉到第 10。
                # 量级：现状（块通道关）下 89 题前 10 共 878 个槽位里有 39 个（4.4%）是父条副本、
                # 涉及 29 题，其中 19 个的分数被这样压低（最大 −0.42）。名次目前恰好没翻，
                # 但这是"强条可能被自家块压死"的隐患，属于迟早会咬人的那种。
                # 只取 max：父条没被直接命中时（fetched 出来的那条）没有 score，行为与原来一致。
                parent_item["score"] = max(float(parent_item.get("score") or 0.0),
                                           float(chunk.get("score") or 0.0))
                snippet = str(chunk.get("content") or "").strip()
                if snippet and snippet not in str(parent_item.get("content") or ""):
                    parent_item["content"] = (
                        str(parent_item.get("content") or "") + "\n\n【命中片段】" + snippet[:500]
                    ).strip()
                parent_item["trace"] = dict(parent_item.get("trace") or {})
                parent_item["trace"]["parent_of_chunk"] = 1
                parent_item["matched_chunk_id"] = chunk["id"]
                out.append(parent_item)
                done.add(pid)
                continue
            if item.get("kind") == "doc_chunk":
                continue  # 没进 emit_at 的块（超额度或被同篇更好的块取代）不再占位
            out.append(item)
        return out[:k]
    def _chunk_parent_id(self, mid: str) -> str:
        try:
            row = self.db.q1("SELECT meta FROM memory WHERE id=?", (mid,))
            return str(json.loads(row["meta"] or "{}").get("parent_id") or "") if row else ""
        except Exception:
            return ""
    def _vector_topk(self, qvec: np.ndarray, limit: int, where: str, params: list[Any]) -> list[tuple[str, float]]:
        # T-429 P1-4：policy.vec.engine == 'matrix' 时强制走缓存矩阵路径（A/B 用，默认 auto=sqlite-vec）
        if str((self.db.policy() or {}).get("vec.engine") or "auto") == "matrix":
            ids, mat = self._matrix(where, params)
            if not ids:
                return []
            sims = mat @ np.asarray(qvec, dtype=np.float32)
            order = np.argsort(-sims)[:limit]
            return [(ids[int(i)], float(sims[int(i)])) for i in order]
        if self.db.vec_ready:
            try:
                q = json.dumps([float(x) for x in qvec])
                rows = self.db.q(
                    "SELECT memory_id, distance FROM vec_index WHERE embedding MATCH ? AND k = ? ORDER BY distance",
                    (q, limit * 4),
                )
                # 2026-11-29 换算修正：vec0 用欧氏距离、向量已归一化，d² = 2−2cos，
                # 真实余弦 = 1 − d²/2。旧写法 1 − d/2 会把高相似度算小三分之一
                # （0.9004 真实 → 0.7768 旧值），见交接单第三节与 _metricchk.py。
                ids = [(r["memory_id"], 1.0 - float(r["distance"]) ** 2 / 2.0) for r in rows]
                # perf-20261127：这里只要 id 做权限过滤，别把 embedding 整行拉回来
                # 2026-12-05（W1-#118）：一次检索里本函数会被调 7 次，每次都为权限过滤
                # 全表扫一遍 memory（实测 90ms/次、累计 627ms，占 1.1s 的一多半）。
                # where+params 在同一次检索里完全相同，结果只取决于库版本，于是缓存。
                # 与 matrix 缓存共用 _vec_dirty：写入即失效，不新增一致性风险。
                # 失效信号用 SQLite 的累计写行数：读路径不动它，任何写入都会 +1。
                # 旧写法借 _vec_dirty，但 KNN 走 sqlite-vec 时不经过 _matrix，
                # 没人把 _vec_dirty 复位（实测 search 后恒为 True）→ 缓存 0 命中。
                _ver = getattr(self.db, "conn", None)
                _ver = _ver.total_changes if _ver is not None else 0
                # 2026-12-05（W4 T-1205-51，P0 修正）：旧键是 (where, params, _ver)，
                # 但缓存里存的是「本次这几个候选 id 的可见集合」。同一进程连续检索、
                # 中间没有写入时 _ver 不变，第二道题就会拿到第一道题的候选集合，
                # 自己召回的候选不在里面就被当成不可见丢掉 —— 线上检索的正确性 bug
                # （实证：先问尺子第 1 题，再问 Q72，正确答案直接掉出前五；清缓存即恢复）。
                # 现在把候选 id 序列并进键；候选顺序会变，先排序再去重做键。
                _cand = tuple(sorted({i for i, _ in ids}))
                _akey = (where, tuple(params), _ver, _cand)
                _slots = self._vec_cache.get("allowed")
                if not isinstance(_slots, dict):
                    _slots = {}
                    self._vec_cache["allowed"] = _slots
                if _akey in _slots:
                    allowed = _slots[_akey]
                else:
                    # 只判候选这几个 id 的可见性：把 id IN 放前面走主键 seek，
                    # 实测 34 个约 20ms；而取全集要返回 8692 行、65~105ms，
                    # 分批 IN 又要扫全表。缓存命中后两者都归零。
                    allowed = set()
                    _ids = [i for i, _ in ids]
                    for _i in range(0, len(_ids), 200):
                        _chunk = _ids[_i:_i + 200]
                        allowed |= {r["id"] for r in self.db.q(
                            "SELECT id FROM memory WHERE id IN (" +
                            ",".join("?" * len(_chunk)) + ") AND " + where,
                            _chunk + params)}
                    while len(_slots) >= 4:
                        _slots.pop(next(iter(_slots)))
                    _slots[_akey] = allowed
                out = [(i, s) for i, s in ids if i in allowed][:limit]
                if out:
                    return out
            except Exception as exc:
                log.warning("sqlite-vec knn failed (%s); using numpy", exc)
                self.db._vec_ready = False
        ids, mat = self._matrix(where, params)
        if not ids:
            return []
        sims = mat @ np.asarray(qvec, dtype=np.float32)
        order = np.argsort(-sims)[:limit]
        return [(ids[i], float(sims[i])) for i in order]
    def _large_sims(self, qvec, ids: list[str]) -> dict[str, float]:
        """候选条目的超大模型余弦。没算过的直接跳过、不报错——可以边跑边补。"""
        if qvec is None or not ids:
            return {}
        ph = ",".join("?" * len(ids))
        rows = self.db.q(
            f"SELECT id, embedding_large FROM memory "
            f"WHERE id IN ({ph}) AND embedding_large IS NOT NULL", ids)
        q = np.asarray(qvec, dtype=np.float32)
        qn = float(np.linalg.norm(q)) or 1.0
        out: dict[str, float] = {}
        for r in rows:
            blob = r["embedding_large"]
            if not blob:
                continue
            v = unpack(blob)
            vn = float(np.linalg.norm(v)) or 1.0
            out[r["id"]] = float(np.dot(q, v) / (qn * vn))
        return out
    def _sim_material(self, content: str, meta: dict | None) -> tuple[str, str]:
        text = content
        try:
            raw = (meta or {}).get("raw") if isinstance(meta, dict) else None
            if isinstance(raw, str) and raw.strip():
                r = raw.strip()
                # 2026-12-05（T-1205-93）：raw_src=="content" 说明 raw 只是正文的副本，
                # 不是主人原话。正文改过之后副本就过期了，再拿它当向量材料 =
                # 改正文白改（实测 4639 条卡在这个状态，占活跃库 34%）。
                # 这里把过期副本当不存在，回落到正文；独立原话不受影响。
                if str((meta or {}).get("raw_src") or "") == "content" and r != content.strip():
                    r = ""
                # 2026-11-29 修：原来 raw 一有值就【整段替换】content 当向量材料，
                # 于是 raw 只要写短了（比如把主人的一句指令「重启，拉长」当 raw 传），
                # 正文就完全进不了向量——实测「白板保留期改成一年」那条的余弦只有 0.30，
                # 498 条里排第 233 名，任何问法都捞不到。
                # 原话的价值是「主人自己的用词」，正文的价值是「完整语义」。
                # 2026-11-29 实测定量后分成两档，只改原来出问题的那一档：
                #   ① raw 明显短于正文（不足 40%）：raw 在前 + 正文在后。原来这种 raw 会
                #      整段替换正文，于是「白板保留期改成一年」那条 raw 只写了「重启，拉长」，
                #      余弦只有 0.30、498 条里排第 233，任何问法都捞不到。
                #   ② raw 与正文体量相当（≥40%）：仍照旧只用 raw。这种 raw 本身就是主人
                #      的完整说法，正是要被搜的那份；改成正文反而降分
                #      （实测 Q23「几台电脑之间怎么同步文件」、Q25「备分策略」会掉出前八）。
                if r and len(r) < len(content) * 0.4 and r not in content:
                    text = r + "\n" + content
                elif r:
                    text = r
                else:
                    text = content
                if str(self.db.policy().get("redact.mode") or "on") != "off":
                    text, _ = redact_credentials(text)
        except Exception as exc:      # 原话不可用就退回改写稿，绝不因此改不动记忆
            log.warning("sim_material fallback: %s", exc)
            text = content
        return text, normalize(text)
    def _matrix(self, where: str, params: list[Any]):
        key = (where, tuple(params), self.embedder.name)
        cached = self._vec_cache.get("matrix")
        if cached and not self._vec_dirty and cached["key"] == key:
            return cached["ids"], cached["mat"]
        rows = self.db.q(f"SELECT id, embedding FROM memory WHERE {where} AND embedding IS NOT NULL", params)
        ids: list[str] = []
        vecs: list[np.ndarray] = []
        for r in rows:
            v = unpack(r["embedding"])
            if len(v) == self.s.embed_dim:
                ids.append(r["id"])
                vecs.append(np.asarray(v, dtype=np.float32))
        mat = np.vstack(vecs) if vecs else np.zeros((0, self.s.embed_dim), dtype=np.float32)
        self._vec_cache["matrix"] = {"key": key, "ids": ids, "mat": mat}
        self._vec_dirty = False
        return ids, mat
    def _similar_in_scope(self, vec: np.ndarray, scope: str, limit: int = 3) -> list[tuple[str, float]]:
        where, params = self._where(scope=scope)
        return self._vector_topk(vec, limit, where, params)
    def _similar_cross(self, vec: np.ndarray, kind: str, limit: int = 4) -> list[tuple[str, float]]:
        """跨 scope 找同类候选（P1 判定用）：scope 已降级为来源标签，不再当分区。"""
        where, params = self._where(kinds=[kind])
        return self._vector_topk(vec, limit, where, params)
    # 2026-12-11（R5）：外挂笔记标题直喊。
    #
    # 起因：拿 5 篇 ext:edgeever 笔记的**原样标题**当问句去查，只有 2 篇能进第 1，
    # 另外 3 篇连 title_x 通道都没产生。查下来不是排序问题：`_ext_want(q)` 靠词表判断
    # "这句是不是在找笔记"，而「记忆库交接书-20261128（1/2）」「原话通道落地-20261129（1/2）」
    # 「README-部署（1/2）」三个标题里一个词表词都没有（"部署"也不在表里），
    # 于是 ext:* 整段被 where 排除在候选之外——标题一个字都不差也没用。
    #
    # 做法：问句归一后**原样等于**某篇外挂笔记（kind=doc）的标题时，直接放开 ext。
    # 只认整句相等，不做包含匹配：包含会把「部署」这种泛词问句也带进来，
    # 那正是 12-05 把 ext 默认排除要避免的占位问题。
    def _ext_title_hit(self, q: str) -> bool:
        _qn = (normalize(q) or "").strip()
        # 门槛放在 10：实测把 6 放开时，「README」这种通用短标题会命中，
        # 于是问「README」也把 900 多条 ext 拉进候选；而真正要救的 5 个长标题归一后都在 13 以上。
        if len(_qn) < 10:
            return False
        now = time.time()
        cache = getattr(self, "_ext_titles_cache", None)
        if not cache or now - cache[0] > 120:
            try:
                rows = self.db.q(
                    "SELECT title FROM memory WHERE state='active' "
                    "AND scope GLOB 'ext:*' AND kind='doc' AND length(title)>9"
                )
                cache = (now, {(normalize(r["title"]) or "").strip() for r in rows})
                self._ext_titles_cache = cache
            except Exception as exc:  # noqa: BLE001
                log.warning("ext title cache failed: %s", exc)
                return False
        return _qn in cache[1]

    def _raw_echo(self, q: str, limit: int = 3) -> list[dict[str, Any]]:
        """2026-11-29（原话旁路 · 他山之石 #19 / Memory Tax 论文）：从 short_talk 里捞最近的原始对话。

        为什么需要它：Memory Tax 实测 11 个记忆系统、99 个格子里 90 个输给"最朴素的切片直接检索"，
        而唯一有效的补丁是"把原始历史也检索一遍，与记忆库结果一起重排"（SimpleMem 73.6 → 82.8）。
        我们最接近原始历史的就是 short_talk——各入口的真实对话流水，还没被提炼成记忆。
        记忆库只能答"我提炼过的事"，答不了"我上周随口说过、但没入库的那句"。

        为什么先只做旁路、不进排序：short_talk 是对话片段、memory 是整理后的条目，两者不在同一平面，
        直接混排会拿"一句口语"去压"一条事实"，题库前 3 命中 100% 的现状会被打乱。
        所以这一版只把它作为旁证随结果一起返回，不改任何名次；等有数据证明它确实能补空缺，再谈进排序。

        召回范围：不是固定天数，跟白板保留期走（expire_at > now）。白板 TTL 拉长到一年后，
        这里自动就能捞到一年内的原话；原来写死的 days 参数没人传、也没进 SQL，已删掉免得误导。
        """
        try:
            terms = segment_terms(q, minlen=2, stop=LIKE_STOP)
            if not terms:
                return []
            # 门槛：只有一个实词时允许单命中；两个以上实词时必须至少命中两个。
            # 起因是实测"今天天气怎么样"这类空问题会靠"怎么样"单独命中一堆无关对话，
            # 单命中门槛下旁路就变成了噪声源，反而盖掉真正的原话线索。
            need = 1 if len(terms) < 2 else 2
            pat = " OR ".join(["content LIKE ?"] * len(terms))
            hit_expr = " + ".join(["(content LIKE ?)"] * len(terms))
            vals = ["%" + t + "%" for t in terms]
            rows = self.db.q(
                "SELECT ts, client, role, talker, content FROM short_talk "
                "WHERE expire_at > ? AND role != 'digest' AND (" + pat + ") "
                "AND (" + hit_expr + ") >= ? "
                "ORDER BY (" + hit_expr + ") DESC, (role = 'user') DESC, ts DESC LIMIT ?",
                [now_iso()] + vals + vals + [need] + vals + [max(1, int(limit))],
            )
            out = []
            for r in rows:
                c = (r["content"] or "").strip()
                if not c or secret_shaped(c):
                    continue
                out.append({
                    "ts": r["ts"],
                    "client": r["client"],
                    "role": r["role"],
                    "talker": r["talker"],
                    "text": c[:200],
                })
            return out
        except Exception as exc:
            log.warning("raw_echo failed: %s", exc)
            return []
    def _attach_raw(self, items: list[dict[str, Any]]) -> None:
        """2026-11-27（C03）：把 meta.raw（判官改写前的原话）挂到结果上。

        只读，不改分数、不改顺序、不改表结构——原话本来就在返回的行里
        （_fetch_rows 是 SELECT *），只是结果组装的白名单把它漏掉了。
        密钥形状的跳过，退回改写稿；无 raw 的条目干脆不加这个键。
        """
        ids = [str(it.get("id")) for it in items if it.get("id")]
        if not ids:
            return
        try:
            rows = self._fetch_rows(ids, "1=1", [])
        except Exception as exc:                       # 观测/兼容失败不能拖垮检索
            log.warning("attach raw failed: %s", exc)
            return
        raw_of: dict[str, str] = {}
        for row in rows:
            try:
                meta = _to_dict(row).get("meta") or {}
            except Exception:
                continue
            raw = meta.get("raw") if isinstance(meta, dict) else None
            if isinstance(raw, str) and raw.strip() and not secret_shaped(raw):
                raw_of[row["id"]] = raw.strip()
        for it in items:
            raw = raw_of.get(str(it.get("id")))
            if raw:
                it["raw"] = raw
    def _select_cols(self) -> str:
        """除两个向量列外的全部字段。

        2026-12-05（W1-#118c）：原来 SELECT * 会把 embedding(2KB) 和
        embedding_large(8KB) 一起拉回，一次检索 4 批共 290ms 全花在搬这两个
        列上，而调用方一个字节都不读（唯一读 embedding 的 _matrix 走自己的
        窄查询）。这里按 PRAGMA 动态取列名，避免 schema 变更后漏字段。
        """
        key = id(self.db)
        cached = type(self)._SEL_COLS.get(key)
        if cached:
            return cached
        cols = [r["name"] for r in self.db.q("PRAGMA table_info(memory)")]
        keep = [c for c in cols if c not in ("embedding", "embedding_large")]
        sel = ", ".join(keep)
        type(self)._SEL_COLS[key] = sel
        return sel
    def _fetch_rows(self, ids: list[str], where: str, params: list[Any]) -> list[Any]:
        if not ids:
            return []
        # 分批 IN 查询，避免超长 SQL
        sel = self._select_cols()
        out = []
        for i in range(0, len(ids), 200):
            chunk = ids[i : i + 200]
            rows = self.db.q(
                f"SELECT {sel} FROM memory WHERE {where} AND id IN (%s)" % ",".join("?" * len(chunk)),
                params + chunk,
            )
            out.extend(rows)
        return out
    def _mask_query_echo(self, content: str) -> str:
        """把正文里与近期真实问句逐字重合的片段换掉（最多 3 处）。

        起因（T-295 实测连撞两次）：复盘条正文照抄某个真实提问，写库后它靠这层逐字重合
        把自己顶成第 1，把答案条压到第 4。讲规矩拦不住，只能在入口拦。
        """
        qs = self._recent_queries()
        if not qs:
            return content
        out = content
        hit = 0
        for q in qs:
            if hit >= 3:
                break
            if q and q in out:
                out = out.replace(q, "〔问句原样已隐去〕")
                hit += 1
        return out
    @classmethod
    def _query_terms(cls, q: str) -> list[str]:
        """问句拆检索词：去疑问/时间短语 → 按标点断 → 去虚字 → 2-gram。"""
        t = re.sub(r"\s+", "", str(q or ""))
        for p in cls._Q_STOP:
            t = t.replace(p, " ")
        terms: list[str] = []
        for seg in re.split(r"[^\u4e00-\u9fa5A-Za-z0-9]+", t):
            seg = seg.strip()
            if len(seg) < 2:
                continue
            cs = "".join(ch for ch in seg if ch not in cls._Q_CHARS)
            if len(cs) < 2:
                continue
            terms.append(cs.lower())
            # 拉丁/数字单独成词：「dsh容器」里的 dsh 是有用的专名
            terms.extend(m.lower() for m in re.findall(r"[A-Za-z0-9]{2,}", cs))
            # 中文块单独成词再切 2-gram。混排时（dsh容器）不能整段只当一个词，
            # 否则「容器」这个真正的实词就丢了；混着字母直接切又会切出「ds」「h容」这种垃圾
            for zh in re.findall(r"[\u4e00-\u9fa5]{2,}", cs):
                terms.append(zh)
                if len(zh) > 2:
                    # 中文没有空格，长句靠 2-gram 兜住自由语序（"爬山 昨天"也能命中"昨天爬山"）
                    terms.extend(zh[i:i + 2] for i in range(len(zh) - 1))
        seen: set[str] = set()
        out: list[str] = []
        for x in terms:
            if x and x not in seen:
                seen.add(x)
                out.append(x)
        return out[:24]
    @classmethod
    def _match_score(cls, content: str, terms: list[str], whole: str,
                     weights: dict[str, float] | None = None) -> tuple[float, list[str]]:
        """命中得几分：按词的区分度加权算覆盖率，整串出现额外加分。

        2026-11-27 二次修：初版用「命中词数 / 总词数」，实测病在两点——
        (1) 问句拆出来的碎片词（如「出问」）库里根本没有，却照样占分母，
            把真正命中的词压成低覆盖率；
        (2) 常见词（「问题」出现 22/368 条）和稀有词（「回收」只有 1 条）
            给同样权重，导致只命中一个泛词也进前排。
        现在按 df 给权重（越稀有越重），单命中再乘 0.65 逼到后排。
        """
        c = re.sub(r"\s+", "", str(content or "")).lower()
        if not c or not terms:
            return 0.0, []
        hit = [t for t in terms if t in c]
        if not hit:
            return 0.0, []
        # 短词被长词吸收：「出问题」命中后，它切出来的「出问」「问题」不该再各算一次，
        # 否则同一段话被自己重复加分，把只沾到一个概念的条目顶上去
        long_hits = [t for t in hit if len(t) > 2]
        if long_hits:
            hit = [t for t in hit
                   if len(t) > 2 or not any(t != k and t in k for k in long_hits)]
        w = weights or {}
        tot_w = sum(w.get(t, 1.0) for t in terms) or 1.0
        hit_w = sum(w.get(t, 1.0) for t in hit)
        score = (hit_w / tot_w) * 10.0 + len(hit) * 0.6
        if len(whole) >= 4 and whole.lower() in c:
            score += 6.0
        if len(hit) == 1:
            # 只沾到一个词就进前排是最典型的误捞，压下去
            score *= 0.65
        return score, hit
    def _record_trace(self, mode: str, client: str, query: str, items: list[dict[str, Any]],
                      conf: dict[str, Any] | None = None,
                      chan: dict[str, Any] | None = None) -> str:
        tid = "tr_" + uuid.uuid4().hex[:12]
        # 2026-12-06：测试 client 的轨迹打 test: 前缀。
        # 病灶：全库 2998 条 trace 里 2928 条是 full/abtest 等测试脚手架刷的，
        # 任何基于 trace 的比率（回传率、真实使用量）都会被带偏。
        # 这里不丢数据，只打标，统计时 where mode not like 'test:%' 一过滤就干净。
        # 名单与记账护栏 touch_skip_clients 同源，避免两份名单分叉。
        try:
            _r = self.db.execute(
                "SELECT value FROM policy WHERE key=?", ("touch_skip_clients",)
            ).fetchone()
            _skip = json.loads((_r[0] if _r else "") or "[]")
            _cl = str(client or "")
            if _cl in [str(x) for x in _skip] or _cl.startswith("test:"):
                # 2026-12-06：测试脚手架不再写轨迹，直接丢弃。
                # 原来只打 test: 前缀，指望统计时 where mode not like 'test:%' 过滤，
                # 但实际没人过滤，且每天 2700+ 条无价值记录各要一次 commit/fsync。
                # 返回值给空串：调用方拿它做反馈关联，测试脚本本来就不回传。
                return ""
        except Exception:
            pass
        # 2026-12-05（T-1205-109）：空 id 必须在这里挡掉。三个入口（search / inject / inject 模块）
        # 都走这个方法，此前只有一处调用前过滤，结果 3600 条 trace 里 1841 条第一个元素是空串，
        # 让「哪条记忆被召回最多」的统计第一名永远是个空字符串。
        ids = [str(x.get("id") or "").strip() for x in items]
        ids = [i for i in ids if i]
        # S21g：把当次的 confidence 判档一起落下来。没有这两列，"上层在 level2
        # 时还是硬答了"这件事永远只能靠回忆；有了它，3.30 的口径上线后可以直接
        # SELECT conf_level, count(*) 看分布。conf 为空时照旧写 NULL，旧调用方不受影响。
        _lvl = _cim = None
        if isinstance(conf, dict):
            try:
                _lvl = int(conf.get("weak_level")) if conf.get("weak_level") is not None else None
            except Exception:
                _lvl = None
            try:
                _cim = float(conf.get("top_sim")) if conf.get("top_sim") is not None else None
            except Exception:
                _cim = None
        # 2026-12-12（第 49 层）：通道贡献落库。旧调用方不传 chan，写 NULL，照样能读。
        _chan = None
        if isinstance(chan, dict) and chan:
            try:
                _chan = json.dumps(chan, ensure_ascii=False, separators=(",", ":"))
            except Exception:
                _chan = None
        self.db.execute(
            "INSERT INTO recall_trace(id, ts, mode, client, query, item_ids, item_count,"
            " conf_level, conf_sim, chan) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (tid, now_iso(), mode, (client or "unspecified")[:40], (query or "")[:200],
             json.dumps(ids, ensure_ascii=False), len(ids), _lvl, _cim, _chan),
        )
        self.db.commit()
        return tid
    def recall_feedback(
        self,
        trace_id: str,
        used_ids: list[str] | None = None,
        *,
        verdict: str = "",
        note: str = "",
        weight: float = 1.0,
    ) -> dict[str, Any]:
        """客户端回传"这轮实际用到了哪几条"。只有 trace 里的 id 才算数，防止乱填。"""
        row = self.db.q1("SELECT * FROM recall_trace WHERE id=?", (trace_id,))
        if not row:
            raise KeyError(trace_id)
        item_ids = [x for x in json.loads(row["item_ids"] or "[]")]
        used = [i for i in (used_ids or []) if i in item_ids]
        ts = now_iso()
        with self._lock:
            self.db.execute(
                "UPDATE recall_trace SET used_ids=?, used_count=?, verdict=?, note=?, resolved_at=? WHERE id=?",
                (json.dumps(used, ensure_ascii=False), len(used), verdict[:20], note[:200], ts, trace_id),
            )
            self.db.commit()
        # 只有"显式有用"才落 feedback 表。
        # feedback 表的 verdict 会被 _tune_policy 当作命中来调权重；若把"注入存活（injected）"
        # 也写进去，高频被召回的条目会自我加分、越来越容易被召回，形成马太效应。
        # 客户端传 injected 时，信号只留在 recall_trace 里做诊断，不进调权。
        explicit = verdict.lower() in ("useful", "good", "hit", "1", "true")
        if explicit:
            for mid in used:
                try:
                    self.feedback(mid, "useful", query=row["query"] or "", note=note, weight=weight)
                except KeyError:
                    continue
        total = len(item_ids)
        return {
            "trace_id": trace_id,
            "injected": total,
            "used": len(used),
            "rate": round(len(used) / total, 3) if total else 0.0,
        }
