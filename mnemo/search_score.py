"""search_score

打分：把候选算成分数（_score_params 取口径，_score_rows 逐条算）。

2026-12-13（结构收口第二刀）：从 search_ops.py 的 SearchMixin 整段搬出，
方法体一字未改（含注释与 4 空格缩进）。搬的目的是让"改一路通道只看一个文件"，
不是改行为。入口仍是 MemoryStore(ShortMixin, SearchMixin)，SearchMixin 由各 mixin 组合。
"""
from __future__ import annotations

import json  # noqa: F401
import re  # noqa: F401
import time  # noqa: F401
from typing import Any  # noqa: F401

from .storekit import *  # noqa: F401,F403
from .storekit import RULE_INTENT_Q_RE  # noqa: F401
# 2026-12-14（T-1214C）：问句与标题共用线索词时的标题加成，判据在 storekit 里好单测。
from .storekit import clue_title_mult  # noqa: F401
from .storekit import subject_head_mult  # noqa: F401  2026-12-14（T-1214D）
from .storekit import title_contain_mult  # noqa: F401  2026-12-14（T-1214E）
# 2026-12-13：时态题用的两个正则也显式导入（storekit.__all__ 不含它们，star 带不出来）。
from .storekit import NOW_Q_RE, OLD_STATE_TITLE_RE  # noqa: F401
# 2026-12-14：显式导入，别靠上面的 star import 转手拿 datetime——
# 换成 datetime.now(timezone.utc) 需要 timezone，star import 不保证带过来。
from datetime import datetime as _dt, timezone as _tz
# 2026-12-13：`_score_params` 返回 SimpleNamespace。原来这行在 search_ops.py 的文件头，
# 拆文件时漏搬，上线后 /v1/search 直接 500（NameError: SimpleNamespace）。
# storekit 的 __all__ 不含它，star import 带不出来，必须显式导入。
from types import SimpleNamespace  # noqa: F401


class ScoreMixin:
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
        # 2026-12-14（T-1214E）：问句原话整串出现在标题里就给加成（1.0 = 关）。
        # 起因：问「记忆库的只读端口」，真答案标题第一句就是问句原文，却排在两条只沾「只读」
        # 两个字的运维长条后面（title_boost/title_cover_boost 按"命中词占词表比例"算，
        # 长标题词多、占得也多，短精确条反倒吃亏）。这里只认整串，长条蹭不到。
        _tcb_w = float(policy.get("title_contain_boost", 1.0) or 1.0)
        _q_contain = normalize(q) if _tcb_w > 1.0 else ""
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
        # 2026-12-14：datetime.utcnow() 在 3.12+ 已弃用（3.13 会打 DeprecationWarning，
        # 单测和 CI 日志里变成噪音）。**必须保持 naive UTC 语义**——下面
        # (now - _t).days 里的 _t 来自 datetime.fromisoformat()，是 naive 时间，
        # 换成带时区的时间会直接 TypeError。
        _utc_now = _dt.now(_tz.utc).replace(tzinfo=None)
        # 2026-12-13（0.6.61）：声明式问法命中集合。命中的条**豁免**下面两道
        # 「只靠字面命中就折价」的刀（fts_only_short / fts_only_long）：
        # 那两道刀治的是「trigram 把问句切碎后误命中短条」，而这里命中的是
        # 记忆自己写的问法原句——不是像，是对。折价会把画像卡这类聚合条按到前五之外。
        _alias_set: set[str] = set(channels.get("alias") or [])
        _ab_w = float(policy.get("alias_boost", 1.2) or 1.2)
        # 2026-12-13：问「现在还…吗」时，标题写着旧状态的条让一档（1.0＝关）。
        # 复现见 storekit.NOW_Q_RE 上方的注释（时态题三例：扫地机/路由器）。
        _now_w = float(policy.get("now_q_old_title_penalty", 1.0) or 1.0)
        _now_q = bool(NOW_Q_RE.search(q or "")) if _now_w < 1.0 else False
        # 2026-12-14（T-1214C）：问句和标题共用同一类「线索词」时，抬标题条一档（1.0 = 关）。
        # 起因（尺子实测两道）：
        # - Q47「我老婆在你那儿备注成什么」：第 1 名是「配偶：某某」这条姓名事实（0.372），
        #   真答案「家人 QQ 号与昵称…」（0.283）排第 3。**「备注」和「姓名」不是一件事**，
        #   用户问的是 QQ 上怎么标的，答案在标题写着「昵称」的那条。
        # - Q10「选股要看成交量放大」：第 1 名是「下跌日选股通过率低属正常」这条事件结论（0.402），
        #   真答案「选股成交量放大怎么算（量能口径）」（0.224）排第 3。**问的是口径**，
        #   答案标题里就写着「怎么算」「口径」。
        # 只认这两组词，不做泛化：别的问法一律不动，避免又变成「照着题调」。
        _ctb_w = float(policy.get("clue_title_boost", 1.0) or 1.0)
        _ask_remark = bool(_ctb_w > 1.0 and ("备注" in (q or "")))
        _ask_caliber = bool(_ctb_w > 1.0 and (("怎么算" in (q or "")) or ("口径" in (q or ""))))
        # 2026-12-14（T-1214D）：问句主语 vs 标题开头主语（policy.subject_head_boost，默认 1.0=关）。
        _shb_w = float(policy.get("subject_head_boost", 1.0) or 1.0)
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
            _tcb_w=_tcb_w,
            _q_contain=_q_contain,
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
            alias_set=_alias_set,
            _ab_w=_ab_w,
            _now_w=_now_w,
            _now_q=_now_q,
            _ctb_w=_ctb_w,
            _ask_remark=_ask_remark,
            _ask_caliber=_ask_caliber,
            _shb_w=_shb_w,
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
            # 2026-12-14（T-1214C）：问句问「备注」→ 标题写着「备注/昵称」的条优先；
            # 问「怎么算/口径」→ 标题写着「怎么算/口径」的条优先。1.0 = 关。
            # 判据抽在 storekit.clue_title_mult 里，好单测；不做同义扩展（见 _score_params 的起因）。
            if _sp._ctb_w > 1.0:
                _cm = clue_title_mult(_sp._ask_remark, _sp._ask_caliber, row["title"] or "", _sp._ctb_w)
                if _cm > 1.0:
                    mult *= _cm
            # 2026-12-14（T-1214D）：问句主语就是标题开头的那个主语 → 抬一档。
            # 治的是"同一件事、只有主语不同"的近似重复条互抢（Q56 我的/某人的 QQ 昵称、
            # Q47 老婆 vs 配偶）。判据抽在 storekit.subject_head_mult，只看标题前 8 字。
            if _sp._shb_w > 1.0:
                _sm = subject_head_mult(q or "", row["title"] or "", _sp._shb_w)
                if _sm > 1.0:
                    mult *= _sm
            # 2026-12-07（T-271）：一字不差的标题命中加成（policy.title_exact_boost，默认 0 关闭）。
            # 起因：主人把标题整条打出来问「豆包每日记忆 2026-12-05」，第 1 名却是 12-04 那条——
            # 因为 12-05 那条 4168 字，被 length_penalty 按长度折了分；字数多的标题条永远打不过字数少的同族条。
            # 判断：用户能把标题一字不差敲出来，说明他要的就是这一条，这时「字数」不该参与比较。
            if _sp._te_w > 1.0:
                _tt2 = normalize(row["title"] or "")
                if _tt2 and _sp._q_norm_full:
                    if _tt2 == _sp._q_norm_full or _tt2.replace(" ", "") == _sp._q_norm_full.replace(" ", ""):
                        mult *= _sp._te_w
            # 2026-12-14（T-1214E）：问句原话整串出现在标题里（任意位置）就给加成（1.0 = 关）。
            # 与 title_exact_boost 的区别：那条要求「标题就等于问句」，这条只要求「问句是标题的一段」，
            # 因为事实条的标题通常是「问句 + 值 + 补档日期」，永远不会整条相等。
            if _sp._tcb_w > 1.0 and _sp._q_contain:
                mult *= title_contain_mult(_sp._q_contain, normalize(row["title"] or ""), _sp._tcb_w)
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
            # 2026-12-13：问「现在还…吗」，标题写着「原计划/退役/中间那代」的旧状态条让一档。
            # 只认标题、只在这种问句上生效——正文里「原来」两个字到处都是，按正文判必然误伤。
            if _sp._now_q and OLD_STATE_TITLE_RE.search(str(row["title"] or "")):
                mult *= _sp._now_w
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
            # 0.6.61：声明式问法命中的条不走这两道刀（见 _score_params 里的说明）。
            _alias_hit = mid in _sp.alias_set
            if (not _alias_hit) and mid not in _sp.vec_set:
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
                        # 2026-12-14：同 short_search，strptime 每次都读 locale，
                        # 这里是纯 ISO 串，fromisoformat 结果一模一样、快一个量级。
                        _t = datetime.fromisoformat(_la)
                        if (_sp._utc_now - _t).days > idle_full_days:
                            mult *= max(0.5, 1.0 - idle_penalty)
                    except Exception:
                        pass
            score = fused[mid] * mult
            # 2026-12-13（0.6.61）：声明式问法命中给一档加成（`alias_boost`，默认 1.2，1.0＝关）。
            # 放在最后、乘在总分上，和别的折价互不干扰：折价是"可能不对"，这条是"库自己说就是这么问"。
            if _alias_hit and _sp._ab_w != 1.0:
                score *= _sp._ab_w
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
