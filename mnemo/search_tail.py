"""search_tail

尾段：排序/降权阶梯、父条折叠、画像置顶、出口整形、召回轨迹落库。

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


class TailMixin:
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

        # 2026-12-13（0.6.40）：按阶段切块。每块只吃 results、只吐 results，
        # 块内代码逐行未改；ctx 的字段经下面这 10 行显式传参，不再隐式共享局部变量。
        results = self._tail_promote(results, k, policy, prefetch_where, params_promote, _id_topic)
        results = self._tail_guard(results, q, k, policy, prefetch_where, params_promote,
                                   include_archived, scope, scopes, as_of, include_ops)
        results = self._tail_diary(results, q, policy, prefetch_where, params_promote)
        results = self._tail_demote(results, q, policy)
        results = results[:k]
        if include_raw:
            self._attach_raw(results)
        if touch:
            self._touch_many([item["id"] for item in results], policy=policy)
        trace_id = self._tail_trace(results, q, client, channels, ctx.chan_trace, trace)
        results = self._tail_profile_card(results, q, k, policy, scope, with_profile)
        return self._tail_pack(results, trace_id, q, q_raw, typo_applied, expanded_ids,
                              k, channels, policy, t0, _t_ch)

    def _tail_promote(self, results, k, policy, where, params, id_topic):
        """父条提升 + 定义型标题钉第 1（P1-C / T-285）

        2026-12-13（0.6.40）：从 _search_finalize 原样搬出，只把 ctx 展开名换成形参。
        """
        # --- P1-C：命中的是分块时，把父条一起顶上来（父摘要给上下文，块给细节）
        results = self._chunk_parent_promote(results, k, policy, where=where, params=params)
        # 2026-12-07（T-285）：定义型问句（「X 是谁 / X 是什么」）把「标题开头就是 X 是/｜」的条钉到第 1。
        # 起因：「助手是谁」的第 1 名一直是「助手发的视频配音用女声」（preference，0.158）——
        # 一条 15 字的指令，靠向量排第 2 就拿下冠军；真正的身份条靠加成只到 0.090 排第 3。
        # 判据很硬：标题必须以主题词开头、紧跟一个字是「是/｜/（/:」。命中就钉第 1，
        # 分数补到榜首 1.02 倍（不是伪造高分，只是让「问它是什么」这个问题由它来答）。
        if id_topic:
            for _ix, _it in enumerate(results):
                _tit2 = normalize(_it.get("title") or "")
                if _tit2.startswith(id_topic) and _tit2[len(id_topic):len(id_topic) + 1] in ("是", "｜", "（", "(", ":", "："):
                    if _ix > 0:
                        _pin = results.pop(_ix)
                        _base = float(results[0].get("score") or 0.0) if results else 0.0
                        _pin["score"] = round(max(float(_pin.get("score") or 0.0), _base * 1.02), 6)
                        _pin["trace"] = dict(_pin.get("trace") or {})
                        _pin["trace"]["identity_pin"] = 1
                        results.insert(0, _pin)
                    break
        # --- P1-B：事实层命中 → 把来源记忆顶到头部（不替代向量，只在前面压一条）
        return results

    def _tail_guard(self, results, q, k, policy, where, params, include_archived, scope, scopes, as_of, include_ops):
        """档案置顶 + 出口总闸（越域/失效统一在出口挡）+ ops 帽子

        2026-12-13（0.6.40）：从 _search_finalize 原样搬出，只把 ctx 展开名换成形参。
        """
        if str(policy.get("profile.mode") or "off").strip().lower() not in {"off", "0", "false", "no", ""}:
            results = self._profile_prepend(results, q, k, policy, where=where, params=params)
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
        return results

    def _tail_diary(self, results, q, policy, where, params):
        """「问日记没说哪天」→ 最新一篇顶到前面；日记帽子只留 diary_cap 篇

        2026-12-13（0.6.40）：从 _search_finalize 原样搬出，只把 ctx 展开名换成形参。
        """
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
                        _fr = self._fetch_rows([_lid], where, params or [])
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
        return results

    def _tail_demote(self, results, q, policy):
        """三档降权：同义回声 / 场景开场 / 所有者与旧代（每档只改 score 并记 trace）

        2026-12-13（0.6.40）：从 _search_finalize 原样搬出，只把 ctx 展开名换成形参。
        """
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
        return results

    def _tail_trace(self, results, q, client, channels, chan_trace, trace):
        """落召回轨迹（只记最终 k 条：首命中通道 top / 最好名次 / 各通道候选数）

        2026-12-13（0.6.40）：从 _search_finalize 原样搬出，只把 ctx 展开名换成形参。
        """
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
                    for _nm, _rk in ((chan_trace or {}).get(_it.get("id")) or {}).items():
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
        return trace_id

    def _tail_profile_card(self, results, q, k, policy, scope, with_profile):
        """档案直查卡：取事实 → 补全多属性 → 排序过滤 → 插卡 → 按 id 去重截断

        2026-12-13（0.6.40）：从 _search_finalize 原样搬出，只把 ctx 展开名换成形参。
        """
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
        return results

    def _tail_pack(self, results, trace_id, q, q_raw, typo_applied, expanded_ids, k, channels, policy, t0, t_ch):
        """组响应：timing / pack / confidence 两档提示 / 原话旁路

        2026-12-13（0.6.40）：从 _search_finalize 原样搬出，只把 ctx 展开名换成形参。
        """
        if str(policy.get("debug.timing") or "") == "on":
            log.warning("search-timing ch=%dms fetch_score=%dms total=%dms q=%s",
                        int((t_ch - t0) * 1000), int((time.time() - t_ch) * 1000),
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
