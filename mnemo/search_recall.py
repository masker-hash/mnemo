"""search_recall

recall 一族（给客户端注入用的另一种入口）与 where 构造。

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


class RecallMixin:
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
            # 2026-12-13（0.6.47）：开场包踢掉脚手架（量具/回放/自测）。
            # 起因：加了对拍工具 open_snapshot.py，第一次把线上库副本的开场包原样打出来，
            # 结果 6 条「最近写入」里有 5 条是 test:audit 的「audit-probe 写入吞吐测试第 19 条」。
            # 新会话拿到的第一屏不是主人的世界状态，是自测残渣。库里这类 scope 共 26 条，
            # 靠"重要性低"挡不住——它们只是"时间新"。
            _scaffold_sql = " AND ".join(
                "scope NOT LIKE '%s%%'" % p for p in ("test", "bench", "replay", "eval", "probe", "s20")
            )
            # 同一次对拍还暴露第二件事：原注释写的是"最近发生的真事（fact/diary/decision/
            # event/note/rule）"，代码却是黑名单（只排 insight/lesson/conclusion），于是
            # doc_chunk 漏了进来 —— 实测改后 6 条里 3 条是 ext:edgeever 的文档块，片段是
            # 表格行和列表行（"| 模型 | 次数 | token |"），当"最近发生的事"念给主人听是噪声。
            # 这刀把它改成白名单，与注释说的口径一致。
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
                "AND kind IN ('fact','diary','decision','event','note','rule','procedure',"
                "'identity','preference') "
                "AND " + _scaffold_sql + " "
                "ORDER BY created_at DESC, id LIMIT ?",
                (limit,),
            ):
                _add(r)
            # 2026-12-13（0.6.47）：再补 1 条「进度·」。
            # 第二段的排除规则（工程域 + insight）是为防工程日志刷屏，但副作用是
            # 「现在做到哪一版」也一起被排掉了——新会话开场只知道主人是谁、家当是什么，
            # 不知道上一班干到哪。上线脚本每版写一条 title 以「进度·」开头的 insight，
            # 这里只取最新一条，不占第二段的名额，也不改变原有 6 条的取法。
            for r in self.db.q(
                "SELECT id, kind, scope, title, content, source, importance FROM memory "
                "WHERE state='active' AND title LIKE '进度·%' "
                "ORDER BY created_at DESC, id LIMIT 1",
                (),
            ):
                _n0 = len(items)
                _add(r)
                if len(items) > _n0:
                    items[-1]["progress"] = True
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
        ops_plain: bool = True,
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
            # 2026-12-14：裸 `ops`（没有冒号）也是运维产物域，必须同样过门。
            # 病灶：GLOB 'ops:*' 只匹配 "ops:" 开头的串，**不匹配** scope='ops' 本身。
            # 实测库里 scope='ops' 有 365 条活跃（运维决策、项目基线、跨端接入记录），
            # 一条都没被门挡住——问「我多重」照样能把它们召回，占掉答案槽；
            # 而门自己盯着的那 56 条 ops:xxx 里，ops:mnemo 只剩 3 条（还有 1 条是状态条）。
            # 这就是体检「域门控：运维问句只 0/3 带出 ops:mnemo」一直红的真因：
            # 不是检索坏了，是**真经验根本不在被检查的那个域里**。
            # 门开着时不用改：`scope NOT GLOB 'ops:*'` 对裸 'ops' 本来就成立，天然放行。
            if include_ops:
                _base += " AND (scope NOT GLOB 'ops:*' OR scope GLOB 'ops:mnemo')"
            elif ops_plain:
                _base += " AND scope NOT GLOB 'ops:*' AND scope != 'ops'"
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
