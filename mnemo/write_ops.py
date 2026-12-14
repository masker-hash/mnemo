"""写入一族：落库、合并、反馈、分诊、索引维护（fts2/向量）。

S5（T-429 P2-3）：从 store.py 的 MemoryStore 迁出，mixin 方式挂回主类。
方法体一字未改（保留 4 空格缩进）。
"""
from __future__ import annotations

# 2026-12-11（R2）：显式声明最常用的 stdlib 名（原靠 storekit 的 star import 带进来）
import json  # noqa: F401
import re
import threading
import time  # noqa: F401
from typing import Any, Iterable  # noqa: F401

from collections import deque

from .llmfallback import post as llm_post
from .storekit import *  # noqa: F401,F403
from .storekit import num_conflict  # T-429 P4-1


# 写入去重的分档计数（进程级，重启清零）。只为回答一个长期没人量的问题：
# 「像但不够像」（余弦 0.45~0.62）的写入到底有多少——它们现在直接当新条进库，
# 是重复条目慢慢长出来的地方。数够了再决定要不要把 merge_zone_min_sim 往下挪。
_DEDUPE_LOCK = threading.Lock()
_DEDUPE_STATS = {
    "writes": 0,        # 走完去重流程的写入次数
    "exact": 0,         # 指纹相同，直接复用
    "near": 0,          # 余弦 ≥ dedupe_near，合并进旧条
    "near_blocked": 0,  # 过了 0.96 但被数值守卫/同原话守卫拦下，另存新条
    "judge": 0,         # 落进灰区，交给判官
    "below": 0,         # 余弦不到灰区下界，直接当新条
    "edge": 0,          # 其中余弦 0.45~灰区下界：最可疑的一档
    "same_zone": 0,     # 同 scope 里 0.62~0.96 的配对：原先没人管，直接当新条
    "same_judge": 0,    # 其中真的送去判官的（>= dedupe.same_scope_min）
}
_DEDUPE_EDGE: deque = deque(maxlen=5)   # edge 样本 (mid, cos)，只给 /health 看着用
_DEDUPE_SAME: deque = deque(maxlen=5)   # same_zone 样本 (mid, cos)
# 2026-12-14（0.6.79）：判官到底回了什么，一直没人记。灰区那 0.62~0.96 的写入每次都要等它
# 0.7~0.8 秒，但如果它九成回 complement（"同类不同事"），这一档就是在烧延迟买安全。
_JUDGE_VERDICTS: dict[str, int] = {}   # duplicate/conflict/complement/unrelated/timeout/…
_JUDGE_ACTIONS: dict[str, int] = {}    # 判官处置动作：resolved/split/merge/shadow/guarded/…


def dedupe_stats() -> dict[str, int]:
    with _DEDUPE_LOCK:
        d = dict(_DEDUPE_STATS)
        d["edge_samples"] = [{"mid": m, "cos": c} for m, c in _DEDUPE_EDGE]
        d["same_zone_samples"] = [{"mid": m, "cos": c} for m, c in _DEDUPE_SAME]
        d["judge_verdicts"] = dict(_JUDGE_VERDICTS)
        d["judge_actions"] = dict(_JUDGE_ACTIONS)
        return d


def _norm_tags(tags: Any) -> list[str]:
    """把 tags 归一化成干净的字符串列表（写口统一入口）。

    2026-12-10（S-1210）：`distill.py` 传的是字符串 `"distill,topic"`，而所有写口
    都写成 `for t in (tags or [])` —— 字符串被逐字符拆开，库里落成
    `["d","i","s","t","i","l","l",",","t","o","p","i","c"]`。全部 mnemo-distill
    来源的条目都带这种脏标签，而且看不出来（搜索、面板都正常显示）。
    修在边界上：字符串按逗号/分号/空白切，其余可迭代对象逐个 str()。
    """
    if tags is None:
        return []
    if isinstance(tags, str):
        parts = re.split(r"[,，;；\s]+", tags)
    else:
        parts = [str(t) for t in tags]
    return sorted({p.strip() for p in parts if p and p.strip()})


from dataclasses import dataclass, field  # noqa: E402


@dataclass
class WriteCtx:
    """一次写入在进入锁之前的全部产物 + 锁内要回传的结果。

    为什么要它：remember() 原来是 375 行、共享 20 多个局部变量，锁内那段（去重/合并/落库）
    根本没法单独读。把 A/B/C 段的产物收进这个对象后，"锁内写库"成了一个只依赖 ctx 的方法；
    跨段结果（mid / edges / judge_pair）也回写在这里，而不是靠一堆 return。
    """

    # ---- A/B/C 段给定（进入锁之前就确定）
    content: str
    norm: str
    chash: str
    scope: str
    kind: str
    imp: float
    conf: Any
    tags_l: list
    ents: list
    meta: dict
    ts: str
    source: str
    actor: str
    link: bool
    defer_commit: bool
    pol: dict
    pinned: bool
    title: str
    quote: str
    src_ids: list
    embed: bool
    dedupe: bool
    timing: bool
    mark: Any
    flush: Any
    # ---- 锁内回写
    mid: str = ""
    edges: list = field(default_factory=list)
    judge_pair: Any = None


class WriteMixin:
    def remember(
        self,
        content: str,
        *,
        kind: str | None = None,
        scope: str = "default",
        title: str = "",
        tags: Iterable[str] | None = None,
        source: str = "user",
        actor: str = "",
        importance: float | None = None,
        confidence: float | None = None,
        pinned: bool = False,
        ttl_days: int | None = None,
        meta: dict | None = None,
        dedupe: bool = True,
        embed: bool = True,
        trigger_grow: bool = True,
        link: bool | None = None,
        force: bool = False,
        defer_commit: bool = False,
        quote: str = "",
        source_ids: Iterable[Any] | None = None,
    ) -> dict[str, Any]:
        content = clip(content or "", self.s.max_content_chars)
        if not content:
            raise ValueError("content is empty")
        # ---- T7（2026-12-11）：来源留痕。
        # 病灶：全库 2936 条 active 里 quote 非空 0 条、source_ids 非空 0 条，
        # 于是「这条记忆是谁哪天说的」事后完全查不回来（T8 想回填时发现没有原料）。
        # 这里只做两件事：收下原文片段与来源行号、落库；不参与检索打分。
        # quote 必须过脱敏（原话里可能带口令），长度封顶 200，避免把整段会话抄进来。
        _quote = ""
        try:
            _q = " ".join(str(quote or "").split()).strip()
            if len(_q) >= 8:
                if str(self.db.policy().get("redact.mode") or "on") != "off":
                    _q = redact_credentials(_q)[0]
                _quote = _q[:200]
        except Exception:
            _quote = ""
        _src_ids: list = []
        try:
            for _x in (source_ids or []):
                if isinstance(_x, (int, float)):
                    _src_ids.append(int(_x))
                elif isinstance(_x, str) and _x.strip().isdigit():
                    _src_ids.append(int(_x.strip()))
                elif isinstance(_x, str) and _x.strip():
                    _src_ids.append(_x.strip()[:40])
        except Exception:
            _src_ids = []
        # 2026-12-10（S5-5）：写入分段耗时打点（policy debug.timing=on 才输出）。
        # 起因：dedupe 关、link 关的情况下串行写入还是 280ms/条，凭猜分不清是编码、
        # 字面索引（build_questions）还是提交；打点后一次就知道。
        _wt = str(self.db.policy().get("debug.timing") or "") == "on"
        _wt0 = time.time()
        _wt_marks: list[tuple[str, float]] = []

        def _wt_mark(tag: str) -> None:
            if _wt:
                _wt_marks.append((tag, round((time.time() - _wt0) * 1000, 1)))

        def _wt_flush() -> None:
            """锁内段跑完就打一行 w-mark（闭包留在 remember 里，总耗时口径与拆分前一致）。"""
            if _wt:
                log.warning("w-mark %s total=%.0fms", " ".join("%s=%.0f" % kv for kv in _wt_marks),
                            (time.time() - _wt0) * 1000)

        # 2026-12-07（T-384）：运维报警是系统自己的工作记录，按库规第 20 条
        # 一律走 ops:*，不进她的检索池。
        # 之前这类单子默认落在 default，因为写得新，在按时间衰减的排序里
        # 天天被她的问句捞到前面——5 条报警单总访问 40 次、被夸有用 0 次，
        # 纯占位：她要回想「他今天多累」，头两条是两张审计单。
        # 只认 kind='alert' 一个条件，别的类型一概不碰。
        if kind == "alert" and not (scope or "").startswith("ops:"):
            scope = "ops:audit"
        # ---- 0a) 写入侧凭据脱敏（P2.24）：必须先于 gate / hash / embed，
        # 否则明文会先进 gate_log 和向量，事后再改文本就对不上了。
        redacted: list[str] = []
        if str(self.db.policy().get("redact.mode") or "on") != "off":
            content, redacted = redact_credentials(content)
            if redacted:
                self.db.oplog("redact", "", {"kinds": redacted}, actor=actor)
        # ---- 0a2) 入库闸：正文里别逐字抄近期真实问句（T-296）
        # 只拦「复盘(note)」和「洞察(insight)」两类。规矩(rule)和规程(procedure)不拦——
        # 库里有个已验证有效的做法：规矩条补一行「用户会怎么问」，能把名次从 61 拉到 3
        # （mem_2a78db3cb2e24b40）；那是故意写的问法，不是抄真实提问，一刀切会把这个收益毁掉。
        # 复盘/洞察不一样：它们本来就不是答案，抄了真实提问只会靠字面抢位（T-295 连撞两次）。
        # 命中的片段换写成〔问句原样已隐去〕，并补 tag echo-query + oplog，便于事后核。
        # 放在 normalize 之前，正文一改，norm / 指纹 / 向量都跟着新的走，不会错位。
        if str(self.db.policy().get("echo.mask") or "on") != "off":
            if detect_kind(content, kind) in {"note", "insight"}:
                try:
                    _masked = self._mask_query_echo(content)
                    if _masked != content:
                        content = _masked
                        redacted = redacted + ["query_echo"]
                        tags_l0 = sorted(set(_norm_tags(tags)) | {"echo-query"})
                        tags = tags_l0
                        self.db.oplog("mask_query", "", {"stage": "remember"}, actor=actor or source)
                except Exception as exc:
                    log.warning("mask_query skipped: %s", exc)
        norm = normalize(content)
        chash = content_hash(content)
        scope = scope or "default"
        # 2026-12-04（#108）：link=None 时按 scope 判默认。外挂素材（ext:*）批量灌库
        # 之间没有真关联，"同 scope 相邻"只是入库顺序的巧合，织出的边却会被图扩展
        # 顺边拉进日常注入。调用方显式传 link=True 仍可强制建。
        if link is None:
            link = not str(scope).startswith("ext:")
        kind = detect_kind(content, kind)

        # ---- 0) 写入闸（P0.5）：放在编码之前，垃圾不进向量
        pol = self.db.policy()
        gate_mode = str(pol.get("gate.mode") or "shadow")
        if gate_mode != "off" and not force:
            gv, gs, gr = rule_verdict(content, kind, int(pol.get("gate.min_chars", 12) or 12))
            if gv != "keep":
                self.db.execute(
                    "INSERT INTO gate_log(ts, mid, stage, verdict, score, reason, latency_ms)"
                    " VALUES(?,?,?,?,?,?,?)",
                    (now_iso(), "", "rule", gv, gs, gr, 0),
                )
                self.db.commit()
                if gr == "changelog":
                    # 2026-12-04：AI 工作日志（改造报告 / 备份清单 / 部署哈希 / 目录树）
                    # 不进待审池。三个理由叠在一起：
                    #   ① 它不该进检索池（锁死第 20 条：系统自己的工作记录走 ops:*）；
                    #   ② 它不是重复投递，inbox_reap_dups 判不到（那套只在 memory 里找重复）；
                    #   ③ 它不会有人来捞，于是永久占 pending —— 实测 77 条 pending 里 58 条是它，
                    #      把真正要人拍板的主人原话（board-expiring 那 9 条）压得看不见。
                    # 归档到 jsonl 留痕即可，可 grep、可追溯，不进库不占池。
                    self._archive_changelog(content, source, actor, scope)
                    return {"id": "", "created": False, "archived": True,
                            "gate": {"verdict": gv, "score": gs, "reason": gr}}
                if gate_mode == "on":
                    # 只拦"配置要拦的档"：默认空 = 全放行（等于 shadow），
                    # 由 gate.on_verdicts 指定，如 ["drop"] 只把寒暄碎片转 inbox，短句照常入库。
                    allow = pol.get("gate.on_verdicts") or []
                    if isinstance(allow, str):
                        try:
                            allow = json.loads(allow)
                        except Exception:
                            allow = [x.strip() for x in allow.split(",") if x.strip()]
                    if gv in {str(x) for x in allow}:
                        iid = "inb_" + uuid.uuid4().hex[:16]
                        self.db.execute(
                            "INSERT INTO inbox(id, ts, content, content_hash, scope, source, actor,"
                            " gate_score, gate_reason, gate_stage, status, meta)"
                            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                            (iid, now_iso(), content, chash, scope, source, actor, gs, gr,
                             "rule", "pending", json.dumps(meta or {}, ensure_ascii=False)),
                        )
                        self.db.oplog("gate_inbox", iid, {"verdict": gv, "reason": gr}, actor=source)
                        self.db.commit()
                        return {"id": iid, "created": False, "inbox": True,
                                "gate": {"verdict": gv, "score": gs, "reason": gr}}
        tags_l = _norm_tags(tags)
        # ---- 0b) 入库体检（2026-11-28）：隐私三档 + 规矩识别就地判完，不等事后批处理。
        # 以前这两件都靠扫全库的批处理补，出过两种事：敏感条在批处理跑到之前一直是
        # vis:open（门会原样下发），铁律被存成普通 fact 检索时被压下去（42 条就是这么漏的）。
        # 这里只做字符判断，不调模型，不加延迟；出错一律放过，绝不挡写入。
        try:
            from .intake import intake_tags

            tags_l, _intake_notes = intake_tags(tags_l, scope, kind, title, content)
            if any("rule-core" in n for n in _intake_notes):
                self.db.oplog("intake", "", {"notes": _intake_notes}, actor=source)
        except Exception as exc:
            log.warning("intake skipped: %s", exc)
        ents = extract_entities(content)
        imp = score_importance(content, kind, importance)
        # 2026-11-29（原话通道 · 他山之石 #19）：调用方没传 meta.raw 时落正文兜底，
        # 并用 raw_src 把「有没有真原话」标出来。
        # 为什么不一味留空：C04 已经让「向量与字面索引优先用 raw」，但全库只有 10/485 条有 raw，
        # 等于这条最强的通道一直空转。兜底成正文至少保证新写入的条目有原话材料可查，
        # 而 raw_src=content 能区分「这是原话」还是「这是正文副本」，后续补真原话时不用猜。
        meta = dict(meta or {})
        _raw_probe = meta.get("raw")
        if isinstance(_raw_probe, str) and _raw_probe.strip():
            meta["raw_src"] = str(meta.get("raw_src") or "caller")
        else:
            meta["raw"] = content
            meta["raw_src"] = "content"
        # 2026-12-07（T-332）：meta 里的原话副本也得脱敏，否则正文干净、raw 里躺着明文。
        # 病灶：api.py 把 edgeever 推来的整篇原文塞进 meta.raw（api.py 1302/1340），
        # 而函数开头 0a) 那一步只洗 content。存量 118 条 SSH 密码全是从这个口漏进去的，
        # 而且只改 content 清不掉——meta 里那份副本还在。
        # 按 vis_filter.RAW_KEYS 那四把钥匙一起洗；洗过的字段名并进 redacted 供审计。
        if str(self.db.policy().get("redact.mode") or "on") != "off":
            for _mk in ("raw", "raw_text", "original", "text_raw"):
                _mv = meta.get(_mk)
                if isinstance(_mv, str) and _mv:
                    try:
                        _nv, _mhit = redact_credentials(_mv)
                    except Exception:                       # 洗不干净也绝不挡写入
                        continue
                    if _mhit:
                        meta[_mk] = _nv
                        redacted = list(redacted) + ["meta." + _mk]
        # M3：置信度按来源给初值（用户原话 0.9 / 文档 0.75 / 模型推断 0.6 / 其余 0.8）。
        # 认不出来源的一律 0.8，不硬猜；调用方显式给了 confidence 就照给的来。
        conf = round(float(confidence), 4) if confidence is not None else confidence_for_source(source)
        ts = now_iso()

        # ---- 2026-12-13（0.6.38）：锁内那段搬进 _remember_insert，只把 A/B/C 产物收进 WriteCtx
        ctx = WriteCtx(
            content=content,
            norm=norm,
            chash=chash,
            scope=scope,
            kind=kind,
            imp=imp,
            conf=conf,
            tags_l=tags_l,
            ents=ents,
            meta=meta,
            ts=ts,
            source=source,
            actor=actor,
            link=link,
            defer_commit=defer_commit,
            pol=pol,
            pinned=pinned,
            title=title,
            quote=_quote,
            src_ids=_src_ids,
            embed=embed,
            dedupe=dedupe,
            timing=_wt,
            mark=_wt_mark,
            flush=_wt_flush,
        )
        early = self._remember_insert(ctx)
        if early:
            return early
        mid, edges, judge_pair = ctx.mid, ctx.edges, ctx.judge_pair
        # ---- 2c) 锁外语义判定 + 锁内处置（对调用方是同步语义）
        judged: dict[str, Any] | None = None
        if ctx.judge_pair:
            from .judge import Judge, llm_verdict

            old_row = self.db.q1("SELECT id, content FROM memory WHERE id=?", (ctx.judge_pair[0],))
            if old_row:
                # 2026-12-01：判官模型改为可配置（policy.judge.model），不传则用环境变量。
                # 起因实测：12 次 judge-timeout-or-error 全挤在凌晨 2:44~3:00 批量判官时段，
                # 免费池 agnes-3.0-flash 被同一批请求打满，12 秒超时直接返回 None。
                # 单独发请求时它只要 1.1 秒 —— 排队是"并发打满"造成的，不是模型本身慢。
                # 走配置表的好处在：换模型不用重建容器（docker 环境变量改不了）。
                verdict = llm_verdict(self.s, old_row["content"], content, policy=self.db.policy())
                with self._lock:
                    try:
                        judged = Judge(self).handle(ctx.mid, ctx.judge_pair[0], ctx.judge_pair[1], verdict)
                    except Exception as exc:  # 判定失败不能影响写入本身
                        log.warning("judge handle failed: %s", exc)
                        judged = {"action": "error", "reason": str(exc)[:80]}
                # 判官回什么、最后怎么处置，各记一格（0.6.79）。回 None = 超时/失败，
                # 单列 timeout，别和"回了 complement"混在一起——前者是该修的问题，后者是正常结论。
                try:
                    vtag = (verdict or {}).get("verdict") if isinstance(verdict, dict) else None
                    vtag = str(vtag or "timeout").strip().lower() or "timeout"
                    atag = str((judged or {}).get("action") or "none")
                    with _DEDUPE_LOCK:
                        _JUDGE_VERDICTS[vtag] = _JUDGE_VERDICTS.get(vtag, 0) + 1
                        _JUDGE_ACTIONS[atag] = _JUDGE_ACTIONS.get(atag, 0) + 1
                except Exception:  # 记账不许影响写入
                    pass

        # ---- 3) 自我升级触发：写入累积到阈值就在后台跑一次"反思"
        if trigger_grow:
            self._maybe_background_grow()
        out = {"id": ctx.mid, "created": True, "kind": kind, "scope": scope, "importance": imp, "edges": ctx.edges}
        if judged:
            out["judge"] = judged

        # ---- P1-B2 写入旁路抽事实：后台线程，失败绝不影响这次写入
        # 2026-12-03（第③件）：多一档 shadow。抽出来只落审计文件、不写 profile 表。
        # 起因：抽取层关了这么久（profile.extract=off），现在准不准没人知道，
        # 直接开 on 等于拿生产库试；shadow 先攒样本，人工核过准确率再转 on。
        try:
            _px = str(pol.get("profile.extract") or "off").strip().lower()
            if _px in {"on", "true", "1", "shadow"}:
                if self.s.llm_url and kind not in ("event", "doc_chunk") and len(content) >= int(pol.get("profile.extract_min_chars", 16) or 16):
                    threading.Thread(
                        target=self._bg_extract_profile, args=(ctx.mid, ctx.content, _px == "shadow"), daemon=True
                    ).start()
        except Exception:  # 线程都起不来也不影响主流程
            pass
        return out

    def _remember_insert(self, ctx: WriteCtx) -> dict[str, Any] | None:
        """锁内写入：精确去重 → 近似合并 → 灰区挑候选 → INSERT → fts/vec/oplog/link → 提交。

        2026-12-13（0.6.38）：从 remember() 的 `with self._lock:` 整块搬出，只把
        变量换成 ctx 字段，控制流与每一条 SQL 未改。返回 dict = 命中复用/合并，
        调用方直接 return；返回 None = 已落库，结果写在 ctx.mid / ctx.edges / ctx.judge_pair。
        """
        with self._lock:
            # ---- 1) 精确去重：同 scope 同指纹直接复用（Mem0 NOOP 语义）
            # 2026-12-05：dedupe=false 也不能把一模一样的正文再存一份。
            # 原来 hash 查重只在 dedupe=True 时跑，persona 日记 / EdgeEver 重导入
            # 因此各存了一份，同一段正文在库里最多出现 8 次（纯噪音，还顶高条数）。
            _exact_on = ctx.dedupe or str(ctx.pol.get("dedupe.exact_always") or "on") != "off"
            # T-429 P4-1：数值守卫开关（policy.dedupe.num_guard，默认 on，可一键关闭）
            _num_guard = str(ctx.pol.get("dedupe.num_guard") or "on").strip().lower() not in {"off", "false", "0"}
            if _exact_on and self.s.dedupe_exact:
                row = self.db.q1(
                    "SELECT * FROM memory WHERE content_hash=? AND scope=? "
                    "AND state IN ('active','cold') ORDER BY updated_at DESC LIMIT 1",
                    (ctx.chash, ctx.scope),
                )
                if row:
                    self._touch(row["id"], source=ctx.source)
                    with _DEDUPE_LOCK:
                        _DEDUPE_STATS["exact"] += 1
                    return {
                        "id": row["id"],
                        "created": False,
                        "reason": "exact-duplicate",
                        "kind": row["kind"],
                        "scope": ctx.scope,
                    }

            # 2026-11-27（C04）：算相似度和建字面索引，用主人自己的原话（meta.raw）而不是判官改写稿。
            # 病根：他回忆时用自己说过的词（"不能碰"），改写稿换成了书面语（"禁止任何人访问"），
            # 等于拿别人的词去对他的指纹。content 列一个字节不动，展示仍走改写稿。
            sim_text = ctx.content
            try:
                _raw = (ctx.meta or {}).get("raw") if isinstance(ctx.meta, dict) else None
                if isinstance(_raw, str) and _raw.strip():
                    sim_text = _raw.strip()
                    # 原话没走过 0a) 的脱敏，进向量/索引前补一次，别把凭据烤进索引
                    if str(self.db.policy().get("redact.mode") or "on") != "off":
                        sim_text, _ = redact_credentials(sim_text)
            except Exception as exc:                    # 原话不可用就退回改写稿，绝不因此写不进去
                log.warning("sim_text fallback: %s", exc)
                sim_text = ctx.content
            sim_norm = ctx.norm if sim_text is ctx.content else normalize(sim_text)

            vec = self.embedder.encode_one(sim_text, is_query=False) if ctx.embed else None
            ctx.mark("embed")

            # ---- 2) 近似去重：余弦 >= 阈值视为同一记忆，合并而不是叠加噪音
            same_top = 0.0
            same_id = ""
            if ctx.dedupe and vec is not None:
                cand = self._similar_in_scope(vec, ctx.scope, limit=1)
                if cand:
                    same_top = float(cand[0][1])
                    same_id = cand[0][0]
                if cand and cand[0][1] >= self.s.dedupe_near:
                    # T-429 P4-1：过门槛还要过数值守卫——同一天两次体重（68.2 / 68.5）余弦 0.96，
                    # 但不是同一条事实，合并会把"那天量了几次"压成最后一条。
                    if _num_guard and num_conflict(ctx.content, self._content_of(cand[0][0])):
                        log.info("near-dup 不合并（数值不同）：新=%s | 旧=%s",
                                 ctx.content[:40], self._content_of(cand[0][0])[:40])
                        with _DEDUPE_LOCK:
                            _DEDUPE_STATS["near_blocked"] += 1
                    elif self._same_raw_other_body(cand[0][0], ctx.content, ctx.meta):
                        # 2026-12-10（S-1230）：同原话、不同正文 → 不许合并。
                        # 病根：调用方传了 raw（用户原话）时，索引向量用的是 raw 的向量，
                        # 于是「同一句话触发的两条不同记忆」向量完全相同（实测 cos=1.0000），
                        # 必然过 0.96 门槛、被合并成一条，后写的那条正文直接消失（只并了 tags）。
                        # 实测全库 212 种 raw 被 ≥2 条共用、覆盖 488 条，最多的一句挂了 16 条。
                        log.info("near-dup 不合并（同原话不同正文）：%s", cand[0][0])
                        with _DEDUPE_LOCK:
                            _DEDUPE_STATS["near_blocked"] += 1
                    else:
                        merged = self._merge_into(cand[0][0], ctx.content, ctx.imp, ctx.tags_l, ctx.source, ctx.meta)
                        if merged:
                            with _DEDUPE_LOCK:
                                _DEDUPE_STATS["near"] += 1
                            return merged

            # ---- 2b) 灰区候选：跨 scope、同 kind，留给锁外语义判定（P1）
            #     模型调用必须放在写锁之外，否则每次写入都会拖住全库 1–2 秒。
            judge_pair: tuple[str, float] | None = None
            same_judge = False   # 这次判官调用是不是"同 scope 灰区"这一档
            cross_top = 0.0
            if ctx.dedupe and vec is not None:
                cross = self._similar_cross(vec, ctx.kind, limit=4)
                if cross:
                    cross_top = max(float(c) for _, c in cross)
                # 2026-12-14（0.6.78 二次修）：跨 scope 与同 scope 各可能有一个"该判"的候选，
                # 一次写入只付一次判官调用，所以取**更近**的那一对，别让先扫到的跨 scope
                # 候选把更近的同 scope 候选顶掉。线上实测过这个坑：同 scope 余弦 0.924，
                # 跨 scope 有一对 0.66 先占住 judge_pair，判官回来是 complement，0.924 那条
                # 根本没被看过，直接落成第二份。
                cross_cand: tuple[str, float] | None = None
                for cid_, csim in cross:
                    if self.s.merge_zone_min_sim <= csim < self.s.dedupe_near:
                        if cross_cand is None or csim > cross_cand[1]:
                            cross_cand = (cid_, csim)
                # 2026-12-14（0.6.77/0.6.78）：**同一个 scope** 里 0.62~0.96 的配对原先根本没人管——
                # 跨 scope 的有灰区判定，同 scope 的只过 0.96 那道闸，于是"同一个房间换句话再说
                # 一遍"直接当新条进库，这是重复条目最直接的来源。
                # 但全底下界不能直接用：拿库里现成向量算，2635 条 active 里 90.5% 的同 scope
                # 最近邻都在 0.62~0.96（日记、银行流水、同类工具天然相似），把 0.62 当"该判"
                # 只会白烧调用；>=0.90 的只有 6.4%（168 条），那才是"换句话再说一遍"。
                # 所以对同 scope 再补一个门槛 dedupe.same_scope_min(0.90)；跨 scope 那一路
                # 仍按 merge_zone_min_sim(0.62) 走，不收紧。
                same_cand: tuple[str, float] | None = None
                if same_top >= self.s.merge_zone_min_sim:
                    with _DEDUPE_LOCK:
                        _DEDUPE_STATS["same_zone"] += 1
                        _DEDUPE_SAME.append((same_id, round(same_top, 3)))
                if same_top >= max(self.s.merge_zone_min_sim,
                                   float(ctx.pol.get("dedupe.same_scope_min") or 0.90)):
                    same_cand = (same_id, same_top)
                cands = [("cross", cross_cand), ("same", same_cand)]
                cands = [c for c in cands if c[1]]
                cands.sort(key=lambda c: -c[1][1])
                for tag, pair in cands:
                    if _num_guard and num_conflict(ctx.content, self._content_of(pair[0])):
                        log.info("灰区跳过（数值不同）：%s", pair[0])
                        continue
                    judge_pair = pair
                    same_judge = bool(same_id) and pair[0] == same_id
                    log.info("灰区判官候选：%s cos=%.3f 同scope=%s", pair[0], pair[1], same_judge)
                    break
            # 分档计数（见文件头 _DEDUPE_STATS）：近重复合并那条已经在上面 return 了，
            # 走到这里的只有「灰区交给判官」和「直接当新条」两种，后者里 0.45~下界才是重点。
            edge_hit = False
            with _DEDUPE_LOCK:
                _DEDUPE_STATS["writes"] += 1
                if judge_pair:
                    _DEDUPE_STATS["judge"] += 1
                    if same_judge:
                        _DEDUPE_STATS["same_judge"] += 1
                else:
                    _DEDUPE_STATS["below"] += 1
                    if cross_top >= 0.45:
                        _DEDUPE_STATS["edge"] += 1
                        edge_hit = True

            mid = "mem_" + uuid.uuid4().hex[:16]
            # edge 样本：调 merge_zone_min_sim 的时候要能看见"具体是哪类写入擦边"，
            # 光有计数只能知道多不多，不知道是不是误伤。只留最近 5 条，不带正文。
            if edge_hit:
                with _DEDUPE_LOCK:
                    _DEDUPE_EDGE.append((mid, round(float(cross_top), 3)))
            blob = pack(vec) if vec is not None else None
            cur = self.db.execute(
                "INSERT INTO memory(id, kind, scope, title, content, content_norm, content_hash, tags, entities,"
                " source, actor, importance, confidence, pinned, revision, state, retention, created_at, updated_at,"
                " stored_at, valid_from, deleted_at, embedding, embed_model, meta, quote, source_ids)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    mid, ctx.kind, ctx.scope, ctx.title or ctx.content[:40], ctx.content, ctx.norm, ctx.chash,
                    json.dumps(ctx.tags_l, ensure_ascii=False), json.dumps(ctx.ents, ensure_ascii=False),
                    ctx.source, ctx.actor, ctx.imp, ctx.conf, 1 if ctx.pinned else 0, 1, "active", 1.0,
                    ctx.ts, ctx.ts, ctx.ts, ctx.ts, None, blob, self.embedder.name,
                    json.dumps(ctx.meta or {}, ensure_ascii=False),
                    # 两列都是 NOT NULL DEFAULT '' / '[]'，传 None 会直接 IntegrityError
                    ctx.quote, json.dumps(ctx.src_ids, ensure_ascii=False),
                ),
            )
            rowid = cur.lastrowid
            # 2026-12-11（修 vis 闸门）：自动封档必须同步进清单文件，否则 tag_only_sealed 天天长、
            # vis.ok 变 false、上线第 6 步硬闸门被一条无辜笔记拦死（实测 2026-12-10 那次回滚）。
            # 不抛：清单写不进去也不能让记忆写不进去；owner 优先，只看第一个命中的档位。
            for _lv in ("owner", "sealed", "digest"):
                if ("vis:" + _lv) in ctx.tags_l:
                    try:
                        from .vis_filter import note_level
                        if note_level(_lv, mid):
                            log.info("档位清单补写 %s %s", _lv, mid)
                    except Exception as exc:      # pragma: no cover - 只在磁盘异常时走
                        log.warning("档位清单补写失败（%s %s）：%r", _lv, mid, exc)
                    break
            ctx.mark("insert")
            self._index_fts(rowid, sim_norm)   # C04：字面索引也用原话
            ctx.mark("fts")
            self.db.vec_upsert(mid, blob)
            ctx.mark("vec")
            self.db.oplog("write", mid, {"kind": ctx.kind, "scope": ctx.scope, "imp": ctx.imp}, actor=ctx.source)
            ctx.mark("oplog")
            # 2026-12-04（#108）：link 开关。批量灌库（EdgeEver 400 篇、图库 832 条）
            # 每次写入都无条件建边，一天回涨 14654 条，把 12-03 清到 2154 的成果抹平。
            # 根因不是 trigger_grow —— 那个只关后台"反思"线程，_link 从来没被它管过。
            # 批量素材之间的 semantic/temporal 边是"同 scope 相邻"的巧合，不是真关联，
            # 却会被图扩展顺边拉进日常注入（#107 实测混入 25%）。需要时再显式建。
            edges = self._link(mid, vec, ctx.ents, ctx.scope, ctx.content) if (vec is not None and ctx.link) else []
            # 2026-12-10（S5-5）：批量灌库路径可以「N 条一个事务」——defer_commit=True 时
            # 这条不提交，由调用方（/v1/memories/batch）循环结束后统一 commit 一次。
            # 实测单条写入 133ms（dedupe 关）、20 条串行 7.5 条/秒，瓶颈是每条一次 WAL 提交；
            # 语义不变：同一条连接里后续查询照样看得见本事务未提交的行。
            if not ctx.defer_commit:
                self.db.commit()
            self._vec_dirty = True
            self.writes_since_grow += 1
            # S5-5：批量路径不逐条提交「写入计数」这行 meta —— 它是批提交最大的破坏者，
            # 每次 set_meta 都会把一个事务收口，实测 20 条从 7.5 掉到 3.5 条/秒。
            self.db.set_meta("writes_since_grow", str(self.writes_since_grow), commit=not ctx.defer_commit)
            ctx.mark("meta")
            ctx.flush()
        ctx.mid = mid
        ctx.edges = edges
        ctx.judge_pair = judge_pair
        return None
    def update(
        self,
        mid: str,
        *,
        content: str | None = None,
        title: str | None = None,
        importance: float | None = None,
        pinned: bool | None = None,
        tags: Iterable[str] | None = None,
        scope: str | None = None,
        state: str | None = None,
        meta: dict | None = None,
        kind: str | None = None,
        source: str | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        row = self.db.q1("SELECT * FROM memory WHERE id=?", (mid,))
        if not row:
            raise KeyError(mid)
        # 2026-11-29：owner 区不允许被改到"退役类"状态（deleted/archived/superseded/consolidated）。
        # 内容可以改（改错字、补细节），但整条不能就这么消失。
        if (is_protected(row) and state in PROTECTED_STATES and not force):
            return {"id": mid, "updated": False, "reason": "protected-scope",
                    "note": "owner 区不允许改到 %s，确需请传 force=True" % state}
        sets: list[str] = []
        vals: list[Any] = []
        ts = now_iso()
        new_norm = row["content_norm"]
        sim_norm = new_norm
        _raw_sync = False
        _eff_meta: dict = {}
        if content is not None:
            content = clip(content, self.s.max_content_chars)
            new_norm = normalize(content)
            # C04b：向量与字面索引仍用原话。meta 可能被同一次 update 覆盖，取生效后的那份。
            eff_meta = meta if meta is not None else (_to_dict(row).get("meta") or {})
            if not isinstance(eff_meta, dict):
                eff_meta = {}
            # 2026-12-05（T-1205-105）：正文改了，meta.raw 若是正文副本就必须一起改。
            # 否则向量与字面索引按新正文算，体检 8g 却看到 raw 停在旧正文，永远报红；
            # 更糟的是下一个人读 meta.raw 会拿到一段和正文对不上的旧话。
            if eff_meta.get("raw_src") == "content" and eff_meta.get("raw") and meta is None:
                eff_meta = dict(eff_meta)
                eff_meta["raw"] = content
                _raw_sync = True
            _eff_meta = eff_meta
            sim_text, sim_norm = self._sim_material(content, eff_meta)
            vec = self.embedder.encode_one(sim_text, is_query=False)
            blob = pack(vec)
            sets += ["content=?", "content_norm=?", "content_hash=?", "embedding=?", "embed_model=?"]
            vals += [content, new_norm, content_hash(content), blob, self.embedder.name]
            self.db.vec_delete(mid)
            self.db.vec_upsert(mid, blob)
            self._vec_dirty = True
            ents = extract_entities(content)
            sets.append("entities=?")
            vals.append(json.dumps(ents, ensure_ascii=False))
        if importance is not None:
            sets.append("importance=?")
            vals.append(max(0.02, min(1.0, importance / 5.0 if importance > 1 else importance)))
        # 2026-12-03 补：UpdateBody 早就声明了 title，但 update() 一直不收，
        # 谁调 PATCH /v1/memories/{id} 带 title 就直接 500
        # （TypeError: update() got an unexpected keyword argument 'title'）。
        # 合并重复条目必须同时改标题，所以把这条路补通。标题不参与向量与字面索引，
        # 只影响展示和 _title 分组，改它不需要重建 embedding。
        if title is not None:
            sets.append("title=?")
            vals.append(clip(title.strip(), 200))
        if pinned is not None:
            sets.append("pinned=?")
            vals.append(1 if pinned else 0)
        if tags is not None:
            sets.append("tags=?")
            vals.append(json.dumps(sorted({str(t) for t in tags if str(t).strip()}), ensure_ascii=False))
        if scope:
            sets.append("scope=?")
            vals.append(scope)
        if state:
            sets.append("state=?")
            vals.append(state)
            # 2026-12-05（T-1205-94）：状态和时间戳必须同进同退。
            # 现象一：微信条按 state=active 恢复，deleted_at 还留着旧的 12-04，
            #   检索层看是 active，语义上仍是「删过的条」，宽限期一类的判断会踩到。
            # 现象二：owner 的备用邮箱那条 state=deleted 但 deleted_at 为空（走了 PATCH 这条路，
            #   forget() 才会写时间戳）。两头都得补齐，不然数据是在说谎。
            if state in ("active", "cold") and (row["deleted_at"] or ""):
                sets.append("deleted_at=NULL")
                sets.append("retention=1.0")
            elif state == "deleted" and not (row["deleted_at"] or ""):
                sets.append("deleted_at=?")
                vals.append(ts)
                sets.append("retention=0")
            # 2026-12-11：state 改回 active/cold 时，必须把「已被并走」的指针一起清掉。
            # 实测线上 169 条 active 却带 consolidated_into：其中 127 条是归档后又被恢复，
            # 恢复路径只改了 state、没清指针；自指那条（mem_996269e7246e4cca）就是这条路出来的。
            # active 与 consolidated_into 并存是自相矛盾的状态——既在检索池里，又声明自己已被并进别条。
            if state in ("active", "cold") and (row["consolidated_into"] or ""):
                sets.append("consolidated_into=NULL")
        # 2026-12-04：UpdateBody 早就声明了 kind/source（api.py:93-94，注释还写着
        # 「允许原地改标题/类型/来源」），但 update() 一直不收这两个参数 ——
        # 谁 PATCH 带 kind 或 source 就 TypeError: unexpected keyword argument，直接 500。
        # 声明了却做不到，比没声明更坏：调用方以为能改，实际是崩。
        # 这两个字段不进向量、不进 fts，只影响检索时的 kind 过滤和展示，无需重建索引。
        if kind is not None:
            sets.append("kind=?")
            vals.append(clip(kind.strip(), 40))
        if source is not None:
            sets.append("source=?")
            vals.append(clip(source.strip(), 120))
        if meta is not None:
            sets.append("meta=?")
            vals.append(json.dumps(meta, ensure_ascii=False))
        elif _raw_sync:
            sets.append("meta=?")
            vals.append(json.dumps(_eff_meta, ensure_ascii=False))
        sets += ["updated_at=?", "revision=revision+1"]
        vals.append(ts)
        with self._lock:
            # #88：正文真变了才留底，纯改标题/标签/状态不产生历史垃圾。
            if content is not None and new_norm != row["content_norm"]:
                self._snapshot(row, reason="update")
            self.db.execute(f"UPDATE memory SET {', '.join(sets)} WHERE id=?", vals + [mid])
            if content is not None:
                self._index_fts(row["rowid"] if "rowid" in row.keys() else self._rowid(mid), sim_norm)
            self.db.oplog("update", mid, {"fields": [s.split("=")[0] for s in sets]})
            self.db.commit()
        # 2026-12-11：PATCH 改档同样要跟清单对齐（否则把一条改成 sealed，清单里就没有它）。
        # 直接回读库里的 tags —— 传进来的 tags 可能是生成器，前面那行已经把它消费掉了。
        if tags is not None:
            try:
                _row_now = self.db.q1("SELECT tags FROM memory WHERE id=?", (mid,))
                _tags_now = set(json.loads((_row_now or {}).get("tags") or "[]"))
            except Exception:
                _tags_now = set()
            for _lv in ("owner", "sealed", "digest"):
                if ("vis:" + _lv) in _tags_now:
                    try:
                        from .vis_filter import note_level
                        note_level(_lv, mid)
                    except Exception as exc:      # pragma: no cover
                        log.warning("档位清单补写失败（PATCH %s %s）：%r", _lv, mid, exc)
                    break
        return {"id": mid, "updated": True}
    def ingest(
        self,
        text: str,
        *,
        title: str = "",
        scope: str = "default",
        source: str = "ingest",
        actor: str = "",
        force: bool = False,
    ) -> dict[str, Any]:
        """长文档入库：父摘要 + 240~400 字段落，幂等（同文重复投递不重复写）。"""
        raw = (text or "").strip()
        if not raw:
            raise ValueError("text 不能为空")
        pol = self.db.policy()
        if not _truthy(pol.get("ingest.enabled", False), default=False):
            raise ValueError("ingest.enabled=false（先用 PUT /v1/policy/ingest.enabled?value=true 打开）")
        cmin = int(pol.get("ingest.chunk_min", 240) or 240)
        cmax = int(pol.get("ingest.chunk_max", 400) or 400)
        h = content_hash(raw)
        if force:
            # W1-#113：force 是「重建」而不是「再写一份」。旧父条 + 旧块先软删，
            # 否则父条被精确去重复用、块却每次新建，块数按重投次数翻倍。
            olds = self.db.q(
                "SELECT id FROM memory WHERE state='active' AND kind='doc' "
                "AND meta LIKE ? AND meta LIKE ?",
                ("%ingest_hash%", f"%{h}%"),
            )
            for o in olds:
                oid = o["id"]
                kids = []
                for r in self.db.q(
                    "SELECT id, meta FROM memory WHERE state='active' AND kind='doc_chunk'"
                ):
                    try:
                        if json.loads(r["meta"] or "{}").get("parent_id") == oid:
                            kids.append(r["id"])
                    except Exception:
                        continue
                for k in kids:
                    self.db.execute("UPDATE memory SET state='deleted' WHERE id=?", (k,))
                self.db.execute("UPDATE memory SET state='deleted' WHERE id=?", (oid,))
                self.db.oplog(
                    "ingest_force_replace", oid,
                    {"chunks_removed": len(kids), "scope": scope}, actor=actor,
                )
            if olds:
                self.db.commit()
        if not force:
            hit = self.db.q(
                "SELECT id FROM memory WHERE state='active' AND meta LIKE ? AND meta LIKE ? LIMIT 1",
                ("%ingest_hash%", f"%{h}%"),
            )
            if hit:
                return {"id": hit[0]["id"], "created": False, "chunks": 0, "note": "duplicate"}

        if len(raw) <= cmin * 2:
            res = self.remember(
                raw, kind="doc", scope=scope, title=title, source=source, actor=actor,
                meta={"ingest_hash": h, "ingest": "single"},
            )
            return {"id": res["id"], "created": res.get("created", True), "chunks": 0}

        chunks = split_chunks(raw, cmin, cmax)
        summary = raw[:cmax].rstrip() + f"……（全文 {len(raw)} 字，分 {len(chunks)} 段存放）"
        parent = self.remember(
            summary, kind="doc", scope=scope, title=title or raw[:40], source=source, actor=actor,
            meta={"ingest_hash": h, "ingest": "parent", "chunks": len(chunks)},
        )
        pid = parent["id"]
        ids = []
        for i, chunk in enumerate(chunks, start=1):
            r = self.remember(
                chunk, kind="doc_chunk", scope=scope,
                dedupe=False,  # W1-#112b：块归属必须唯一，不能跨父条复用
                title=f"{(title or raw[:20])} · 第{i}段",
                source=source, actor=actor,
                meta={"ingest_hash": h, "parent_id": pid, "seq": i},
            )
            ids.append(r["id"])
        self._lift_chunks_to_parent(pid, ids, actor=actor)
        return {"id": pid, "created": True, "chunks": len(ids), "chunk_ids": ids}
    def forget(self, mid: str, *, hard: bool = False, reason: str = "", force: bool = False) -> dict[str, Any]:
        row = self.db.q1("SELECT * FROM memory WHERE id=?", (mid,))
        if not row:
            raise KeyError(mid)
        # 2026-11-29：owner 区不随常规遗忘/清理删除。确需删除请显式传 force=True。
        if is_protected(row) and not force:
            return {"id": mid, "forgotten": False, "reason": "protected-scope",
                    "note": "owner 区受保护，确需删除请传 force=True"}
        # P2.25 修复：rowid 必须在 DELETE 之前取。原先放在删除之后，
        # hard=True 时 memory 行已没了，_rowid 返回 None → fts 永远清不掉（孤儿索引）。
        rowid = self._rowid(mid)
        with self._lock:
            if hard:
                self.db.execute("DELETE FROM memory WHERE id=?", (mid,))
                # P2.25：硬删同步清边，否则留下悬空引用（软删保留边，记忆可恢复）
                self.db.execute("DELETE FROM edge WHERE source_id=? OR target_id=?", (mid, mid))
                if rowid:
                    self.db.execute("DELETE FROM fts WHERE rowid=?", (rowid,))
                self.db.vec_delete(mid)
            else:
                # 2026-12-03（第 82 节"删除改降权留底"）：软删**不再删全文索引和向量**。
                # 原来这里是"改 state 之后统一删 fts + vec_delete"，等于删了就是彻底退检索，
                # 想恢复得重建索引和向量。而 memory.embedding 列一直留着（2094 条 deleted 全有），
                # 说明数据从来没丢过，丢的只是"能不能被检索到"这件事。
                # 三条检索路径都带 where 过滤（state IN ('active','cold')）：
                #   · 全文：store.py:1090 的 fts JOIN memory ... AND {where}
                #   · 向量：numpy 路径先按 where 取矩阵再算相似度（store.py:1684）
                #   · 列表：_where() 固定 clauses = ["state != 'deleted'"]
                # 所以保留索引和向量不会让删掉的条目重新冒出来，只是把"恢复"从重建变成改状态。
                self.db.execute(
                    "UPDATE memory SET state='deleted', deleted_at=?, updated_at=?, retention=0 WHERE id=?",
                    (now_iso(), now_iso(), mid),
                )
            self.db.oplog("forget", mid, {"hard": hard, "reason": reason,
                                          "kept_index": not hard})
            self.db.commit()
            self._vec_dirty = True
        return {"id": mid, "forgotten": True, "hard": hard,
                "recoverable": not hard}
    def feedback(self, mid: str, verdict: str = "useful", *, query: str = "", note: str = "", weight: float = 1.0) -> dict:
        row = self.db.q1("SELECT * FROM memory WHERE id=?", (mid,))
        if not row:
            raise KeyError(mid)
        useful = 1 if verdict in ("useful", "good", "hit", "1", "true") else 0
        with self._lock:
            self.db.execute(
                "INSERT INTO feedback(ts, memory_id, verdict, weight, query, note) VALUES(?,?,?,?,?,?)",
                (now_iso(), mid, verdict, weight, query, note),
            )
            if useful:
                imp = min(1.0, float(row["importance"]) + 0.02)
                new_r = self._bump_retention(dict(row))
                self.db.execute(
                    "UPDATE memory SET useful_count=useful_count+1, importance=?, "
                    "retention=?, last_access_at=?, access_count=access_count+1 WHERE id=?",
                    (imp, new_r, now_iso(), mid),
                )
            else:
                imp = max(0.05, float(row["importance"]) - 0.03)
                self.db.execute(
                    "UPDATE memory SET useless_count=useless_count+1, importance=?, retention=retention*0.8 WHERE id=?",
                    (imp, mid),
                )
            self.db.oplog("feedback", mid, {"verdict": verdict, "note": note})
            self.db.commit()
        return {"id": mid, "verdict": verdict}
    def feedback_with_cooldown(
        self,
        mid: str,
        verdict: str = "useful",
        *,
        query: str = "",
        note: str = "",
        weight: float = 1.0,
        cooldown_hours: int = 24,
    ) -> dict[str, Any]:
        """同一条 + 同一种判断，cooldown_hours 内只计一次；改主意换 verdict 仍允许。

        2026-12-01：`/v1/feedback` 原来直接调无护栏的 `feedback()`——MCP 通道有三道护栏
        （最近召回 / evidence / 冷却），HTTP 通道一道都没有。现场证据：2026-11-29 的
        10:45:36 与 10:45:40 两次 useful 打在同一个 id（mem_f656610694af4298）上、只隔 4 秒，
        把它的 useful_count 刷到 3，而这个 id 本身是测试脚本写进去的。

        这里只补"同 verdict 冷却"一道，**不加 evidence 要求**：HTTP 口是给脚本和客户端用的，
        它们手上没有"用户原话"。冷却按 verdict 分开算，是因为用户改主意（先有用后没用）
        必须能改得动，一刀切按 memory_id 冷却会把改口中途挡掉。

        没下沉到 `feedback()` 本体：`recall_feedback` 走的是 trace 级回写，一天内多次
        用到同一条记忆是正常语义，下沉会把它误杀。
        """
        if verdict in ("useful", "useless"):
            since = time.strftime(
                "%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - cooldown_hours * 3600)
            )
            dup = self.db.q1(
                "SELECT count(*) AS n FROM feedback WHERE memory_id=? AND ts>=? AND verdict=?",
                (mid, since, verdict),
            )
            if dup and int(dup["n"]) > 0:
                return {
                    "ok": False,
                    "id": mid,
                    "skipped": "cooldown",
                    "reason": f"{cooldown_hours} 小时内已经用同样的判断给这条打过分，忽略重复请求",
                }
        return {"ok": True, **self.feedback(mid, verdict, query=query, note=note, weight=weight)}
    def feedback_guarded(
        self,
        mid: str,
        verdict: str = "useful",
        *,
        evidence: str = "",
        note: str = "",
        trace_id: str = "",
        client: str = "",
        window_traces: int = 50,
        min_evidence: int = 4,
        cooldown_hours: int = 24,
    ) -> dict[str, Any]:
        """带护栏的反馈（供 MCP / 外部 agent 调用）。

        为什么需要护栏：`feedback()` 本身没有任何校验，任何 agent 都能对任意 id 随便调
        useful —— 每次会 +0.02 importance、retention 拉满、access_count+1。那等于给
        "自我加分"开了个无限制入口，最终退化成马太效应（越被召回越容易被召回）。

        三道硬约束：
          1) 该 id 必须出现在这次对话的召回里（首选 trace_id 精确校验，没传才退回时间窗）
          2) evidence 必填且不少于 min_evidence 字（用户原话，写进 note 可审计）
          3) 同一 id 在 cooldown_hours 内只计一次（防刷）

        拒绝时返回 ok=False + 明确原因，不抛异常，方便 agent 自己纠正。
        """
        if verdict not in ("useful", "useless"):
            return {"ok": False, "id": mid, "reason": "verdict 只能是 useful / useless"}
        ev = (evidence or "").strip()
        if len(ev) < min_evidence:
            return {
                "ok": False,
                "id": mid,
                "reason": (
                    f"缺少证据：evidence 至少要 {min_evidence} 个字，请填用户原话片段"
                    "（例如「对，就是这个」）。不允许凭主观判断标记。"
                ),
            }
        # 2026-12-01：支持短 id。召回文本只给后 8 位（完整 id 太长，模型抄不对）。
        #
        # 2026-12-01：窗口有两条路，优先第一条。
        #
        # (A) 精确模式 —— 调用方把 recall 返回的 trace_id 原样回传，只认那一条召回的 item_ids。
        #     这是唯一无歧义的口径。轨迹表是所有客户端共用的一张：人格侧跑对话回归测试时
        #     会往这里灌闲聊（实测 22:18:07~22:18:15 七秒写了 24 条「在吗」「第0句」「助手你好」），
        #     靠时间窗永远挡不住"别人正在跑测试"，只有 trace_id 能钉死"就是这一次"。
        #
        # (B) 兜底模式 —— 没传 trace_id 的老客户端，退回「最近 30 分钟、非评测、同 client」的窗口。
        #     30 分钟而不是 24 小时：护栏语义是"你只能给刚才这次对话召回的条目打分"，
        #     实测 24 小时太宽——11-30 20:57 那批预热和部署测试仍在窗内，把一条测试召回
        #     当成了「刚才」，放行了一次误写入（feedback 12→13 行，已按备份回滚）。
        #     同 client 隔离：豆包的反馈不该被 persona 的召回放行。
        if trace_id:
            row = self.db.q1("SELECT item_ids FROM recall_trace WHERE id=?", (trace_id,))
            if not row:
                return {
                    "ok": False,
                    "id": mid,
                    "reason": f"没有 id 为 {trace_id} 的召回记录，请确认 trace_id 是否抄错",
                }
            try:
                trace_ids = list(json.loads(row["item_ids"] or "[]") or [])
            except Exception:
                trace_ids = []
            window_desc = f"召回 {trace_id}"
        else:
            since_ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 30 * 60))
            sql = (
                "SELECT item_ids FROM recall_trace "
                "WHERE ts >= ? AND coalesce(client,'') NOT IN ('eval-ruler','eval') "
            )
            args: list = [since_ts]
            if client:
                sql += "AND coalesce(client,'') = ? "
                args.append(client[:40])
            sql += "ORDER BY ts DESC LIMIT ?"
            args.append(window_traces)
            rows = self.db.q(sql, tuple(args))
            trace_ids = []
            for r in rows:
                try:
                    trace_ids.extend(json.loads(r["item_ids"] or "[]") or [])
                except Exception:
                    continue
            window_desc = f"最近 30 分钟内 {len(rows)} 条召回"
        if not trace_ids:
            return {
                "ok": False,
                "id": mid,
                "reason": (
                    "最近 30 分钟内没有任何召回记录，无从确认这条与当前对话有关。"
                    "先让记忆被召回（问一句相关的），再来给那一次的结果打分；"
                    "或者把 recall 返回的 trace_id 一起传上来。"
                ),
            }
        raw_id = str(mid).strip().lstrip("#")
        if not raw_id.startswith("mem_"):
            cand = {i for i in trace_ids if i.endswith(raw_id)}
            if len(cand) == 1:
                mid = cand.pop()
            elif len(cand) > 1:
                return {"ok": False, "id": raw_id,
                        "reason": "这个短 id 在最近召回里对应多条，请改传完整 id"}
            else:
                return {"ok": False, "id": raw_id,
                        "reason": f"{window_desc}里没有这个短 id，确认是否抄错"}
        if not self.get(mid, touch=False):
            return {"ok": False, "id": mid, "reason": "记忆不存在"}
        seen = mid in trace_ids
        if not seen:
            return {
                "ok": False,
                "id": mid,
                "reason": (
                    f"该 id 不在{window_desc}里。只能给真的被注入过的记忆打分，"
                    "否则无法确认它与当前对话有关。"
                ),
            }
        since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - cooldown_hours * 3600))
        # 2026-12-01：冷却按 verdict 分开算。原来写成 `verdict IN ('useful','useless')`，
        # 等于 24 小时内先说着有用、再发现其实没用也改不动口，把"改主意"挡掉了。
        dup = self.db.q1(
            "SELECT count(*) AS n FROM feedback WHERE memory_id=? AND ts>=? AND verdict=?",
            (mid, since, verdict),
        )
        if dup and int(dup["n"]) > 0:
            return {"ok": False, "id": mid, "reason": f"{cooldown_hours} 小时内已标记过这条，忽略重复请求"}
        merged_note = ev[:120] + ((" | " + note) if note else "")
        res = self.feedback(mid, verdict, note=merged_note)
        # 2026-12-04（W1-#071）：MCP 单条打分也要回填 recall_trace。
        # 原来这里只写 feedback 表，recall_trace 的 used_ids 永远是空、resolved_at 永远是
        # NULL，于是「这次召回到底哪几条被用上」这个口径在 MCP 侧根本查不出来，
        # 回填率恒为 0，「自我升级」拿不到信号。REST 的 recall_feedback 一直是回填的，
        # 两条入口行为不一致。这里补齐：只在调用方给了 trace_id 时回填，
        # used_ids 累积不覆盖（一条一条打分时逐次追加），失败不影响打分结果。
        if trace_id:
            try:
                cur = self.db.q1(
                    "SELECT used_ids FROM recall_trace WHERE id=?", (trace_id,)
                )
                prev: list[str] = []
                if cur:
                    try:
                        prev = [x for x in (json.loads(cur["used_ids"] or "[]") or [])]
                    except Exception:
                        prev = []
                if mid not in prev:
                    prev.append(mid)
                with self._lock:
                    self.db.execute(
                        "UPDATE recall_trace SET used_ids=?, used_count=?, "
                        "verdict=?, note=?, resolved_at=? WHERE id=?",
                        (
                            json.dumps(prev, ensure_ascii=False), len(prev),
                            verdict[:20], merged_note[:200], now_iso(), trace_id,
                        ),
                    )
                    self.db.commit()
            except Exception:
                pass
        return {"ok": True, **res, "evidence": ev[:200]}
    def feedback_stats(self, days: int = 7) -> dict[str, Any]:
        """反馈统计。两种信号必须分开报，否则"没被打断"会被当成"被引用"：

          survival_rate —— 注入后对话没有中断的比例（injected 信号的落点）
          citation_rate —— 只有客户端显式声明 verdict=useful 的 trace 才算"真被引用"

        历史教训：早期实现把注入存活也写进 feedback 表并记为 useful，
        导致 citation_rate 虚高到 0.8，而实际没有任何一条被显式确认。
        只按"已经回传过"的 trace 算，未回传的不拉低分母。
        """
        days = max(1, min(int(days), 90))
        since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - days * 86400))
        rows = self.db.q("SELECT * FROM recall_trace WHERE ts >= ? ORDER BY ts DESC LIMIT 2000", (since,))
        injected = used_total = 0
        resolved = cited_traces = cited_items = 0
        by_mode: dict[str, dict[str, int]] = {}
        by_kind: dict[str, dict[str, int]] = {}
        hit_map: dict[str, int] = {}
        explicit_verdicts = ("useful", "good", "hit", "1", "true")
        for r in rows:
            ids = json.loads(r["item_ids"] or "[]")
            used = json.loads(r["used_ids"] or "[]")
            if r["resolved_at"]:
                resolved += 1
                injected += len(ids)
                used_total += len(used)
                m = by_mode.setdefault(r["mode"] or "?", {"injected": 0, "used": 0})
                m["injected"] += len(ids)
                m["used"] += len(used)
                if (r["verdict"] or "").lower() in explicit_verdicts:
                    cited_traces += 1
                    cited_items += len(used)
                    for i in used:
                        hit_map[i] = hit_map.get(i, 0) + 1
        if hit_map:
            kinds = {
                r["id"]: r["kind"]
                for r in self.db.q(
                    "SELECT id, kind FROM memory WHERE id IN (%s)" % ",".join("?" * len(hit_map)),
                    tuple(hit_map.keys()),
                )
            }
            for mid, n in hit_map.items():
                k = kinds.get(mid, "?")
                d = by_kind.setdefault(k, {"used": 0, "hits": 0})
                d["used"] += 1
                d["hits"] += n
        fb = self.db.q1("SELECT count(*) AS n FROM feedback")["n"]
        return {
            "window_days": days,
            "traces": len(rows),
            "resolved_traces": resolved,
            "reply_rate": round(resolved / len(rows), 3) if rows else 0.0,
            "injected_items": injected,
            "alive_items": used_total,
            "used_items": used_total,
            "survival_rate": round(used_total / injected, 3) if injected else 0.0,
            "cited_traces": cited_traces,
            "cited_items": cited_items,
            "citation_rate": round(cited_items / injected, 3) if injected else 0.0,
            "feedback_rows": fb,
            "by_mode": by_mode,
            "by_kind": by_kind,
        }
    def associate(self, mid: str, *, hops: int = 1, limit: int = 20, min_weight: float = 0.25) -> dict[str, Any]:
        """联想：沿关系图做加权 BFS，返回邻居与路径（对应 A-MEM 的链接网络）。"""
        if not self.db.q1("SELECT id FROM memory WHERE id=?", (mid,)):
            raise KeyError(mid)
        seen = {mid: 0.0}
        frontier = [(mid, 1.0, [mid])]
        out: list[dict[str, Any]] = []
        for _ in range(max(1, hops)):
            nxt = []
            for cur, curw, path in frontier:
                for e in self._neighbors(cur, limit=12, min_weight=min_weight):
                    w = curw * float(e["weight"])
                    other = e["other_id"]
                    if other in seen and seen[other] >= w:
                        continue
                    seen[other] = w
                    nxt.append((other, w, path + [other]))
                    out.append(
                        {
                            "id": other,
                            "title": e.get("other_title", ""),
                            "relation": e["relation"],
                            "hop": len(path),
                            "weight": round(float(e["weight"]), 3),
                            "path_score": round(w, 4),
                            "path": path + [other],
                            "content": e.get("other_content", ""),
                            "kind": e.get("other_kind", ""),
                        }
                    )
            frontier = nxt
        out.sort(key=lambda x: -x["path_score"])
        return {"id": mid, "neighbors": out[:limit]}
    def _link(self, mid: str, vec: np.ndarray, ents: list[str], scope: str, content: str) -> list[dict[str, Any]]:
        created: list[dict[str, Any]] = []
        ts = now_iso()
        sims: list[tuple[str, float]] = []
        # 1) 语义边：取最近 200 条同 scope 记忆做余弦比较
        cand_rows = self.db.q(
            "SELECT id, content, entities FROM memory WHERE scope=? AND state!='deleted' AND id!=? "
            "ORDER BY created_at DESC LIMIT 200",
            (scope, mid),
        )
        if cand_rows and vec is not None:
            ids, mat = self._matrix(*self._where(scope=scope))
            idx = {m: i for i, m in enumerate(ids)}
            sims: list[tuple[str, float]] = []
            ent_map: dict[str, set[str]] = {}
            for r in cand_rows:
                try:
                    ent_map[r["id"]] = {str(x) for x in (json.loads(r["entities"]) if isinstance(r["entities"], str) else (r["entities"] or []))}
                except Exception:
                    ent_map[r["id"]] = set()
                i = idx.get(r["id"])
                if i is None:
                    continue
                sims.append((r["id"], float(mat[i] @ vec)))
            sims.sort(key=lambda x: -x[1])
            for other, sim in sims[:3]:
                if sim >= 0.55:
                    created.append(self._upsert_edge(mid, other, "semantic", round(min(0.98, sim), 3), f"cos={sim:.3f}", ts))
            # 2) 矛盾/替代边：语义几乎同一条 + 出现"改成/不再"等否定信号 + 实体高度重合
            for other, sim in sims[:3]:
                inter = set(ents or []) & ent_map.get(other, set())
                union = set(ents or []) | ent_map.get(other, set())
                if sim >= 0.92 and inter and len(inter) / max(1, len(union)) >= 0.5:
                    old = self.db.q1("SELECT content, superseded_by FROM memory WHERE id=?", (other,))
                    if old and not old["superseded_by"] and has_negation(content) and not has_negation(old["content"]):
                        created.append(self._upsert_edge(mid, other, "supersedes", 1.0, "negation+high-similarity", ts))
                        self.db.execute(
                            "UPDATE memory SET valid_to=?, superseded_by=? WHERE id=? AND superseded_by IS NULL",
                            (ts, mid, other),
                        )
        # 3) 实体边（Zettelkasten 式共享属性链接）
        if ents:
            for e in ents[:6]:
                rows = self.db.q(
                    "SELECT id FROM memory WHERE scope=? AND state!='deleted' AND id!=? AND entities LIKE ? "
                    "ORDER BY created_at DESC LIMIT 2",
                    (scope, mid, "%" + e + "%"),
                )
                for r in rows:
                    created.append(self._upsert_edge(mid, r["id"], "entity", 0.45, f"entity:{e}", ts))
        # 4) 时序边：同 scope 上一条
        prev = self.db.q1(
            "SELECT id FROM memory WHERE scope=? AND state!='deleted' AND id!=? ORDER BY created_at DESC LIMIT 1",
            (scope, mid),
        )
        if prev:
            created.append(self._upsert_edge(mid, prev["id"], "temporal", 0.35, "prev-in-scope", ts))
        # 5) 因果边：内容里出现"因为/所以/导致/结果"
        if any(m in content for m in ("因为", "所以", "导致", "因此", "结果是")):
            for other, sim in sims[:1]:
                created.append(self._upsert_edge(mid, other, "causal", 0.5, "causal-marker", ts))
        return [c for c in created if c]
    def _upsert_edge(self, src: str, tgt: str, relation: str, weight: float, evidence: str, ts: str) -> dict | None:
        if src == tgt:
            return None
        try:
            exist = self.db.q1(
                "SELECT id, weight FROM edge WHERE source_id=? AND target_id=? AND relation=?", (src, tgt, relation)
            )
            if exist:
                self.db.execute(
                    "UPDATE edge SET weight=MAX(weight, ?), evidence=?, created_at=? WHERE id=?",
                    (weight, evidence, ts, exist["id"]),
                )
                return {"id": exist["id"], "relation": relation, "weight": weight, "updated": True}
            eid = "edge_" + uuid.uuid4().hex[:12]
            self.db.execute(
                "INSERT INTO edge(id, source_id, target_id, relation, weight, evidence, meta, valid_from, created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (eid, src, tgt, relation, weight, evidence, "{}", ts, ts),
            )
            return {"id": eid, "relation": relation, "weight": weight, "target": tgt}
        except Exception as exc:
            log.warning("edge upsert failed: %s", exc)
            return None
    def _content_of(self, mid: str) -> str:
        """取一条记忆的正文，拿不到就当空串。

        T-429 P4-1：db.q1 返回的是 sqlite3.Row，没有 .get()，用 dict 那套会静默吃异常。
        """
        try:
            row = self.db.q1("SELECT content FROM memory WHERE id=?", (mid,))
            return str(row["content"] or "") if row else ""
        except Exception:                       # noqa: BLE001
            return ""

    def _same_raw_other_body(self, mid: str, content: str, meta: dict | None) -> bool:
        """同一条原话触发的两条不同正文 —— 近似去重必须放过（2026-12-10 S-1230）。

        为什么需要这道守卫：写入口径里，索引向量取的是 sim_text，而调用方给了 raw 时
        sim_text 就是 raw。于是「同一句用户原话」产生的 N 条不同记忆，向量一模一样
        （实测 cos=1.0000），必然过 dedupe_near=0.96 被合并，后写的正文只剩 tags 留下。
        实测全库 212 种 raw 被 ≥2 条共用、覆盖 488 条（最多一句挂 16 条）。

        判据只有两条，都要求确定：raw 去掉空白后完全相同，且正文去掉空白后不同。
        任何一条不满足都放行（宁可多一条重复，不许吞掉一条记忆）。
        """
        new_raw = (meta or {}).get("raw") if isinstance(meta, dict) else None
        if not isinstance(new_raw, str) or not new_raw.strip():
            return False
        try:
            row = self.db.q1("SELECT content, meta FROM memory WHERE id=?", (mid,))
        except Exception:                       # noqa: BLE001
            return False
        if not row:
            return False
        try:
            old_raw = (json.loads(row["meta"] or "{}") or {}).get("raw")
        except Exception:                       # noqa: BLE001
            old_raw = None
        if not isinstance(old_raw, str) or old_raw.strip() != new_raw.strip():
            return False
        return (row["content"] or "").strip() != content.strip()

    def _merge_into(self, mid: str, content: str, imp: float, tags: list[str], source: str,
                    meta: dict | None = None) -> dict | None:
        row = self.db.q1("SELECT * FROM memory WHERE id=?", (mid,))
        if not row:
            return None
        keep_longer = len(content) >= len(row["content"])
        new_content = content if keep_longer else row["content"]
        new_imp = max(float(row["importance"]), imp)
        merged_tags = sorted(set(_to_dict(row)["tags"]) | set(tags))
        # 2026-11-27（C04）：合并后仍拿原话算相似度/建索引，别把材料又换回改写稿。
        # 两边谁有新原话就留谁（新写入的优先）。
        old_meta = _to_dict(row).get("meta") or {}
        merged_meta = dict(old_meta) if isinstance(old_meta, dict) else {}
        new_raw = (meta or {}).get("raw") if isinstance(meta, dict) else None
        if isinstance(new_raw, str) and new_raw.strip():
            merged_meta["raw"] = new_raw.strip()
        sim_text = merged_meta.get("raw") if isinstance(merged_meta.get("raw"), str) else new_content
        try:
            if str(self.db.policy().get("redact.mode") or "on") != "off":
                sim_text, _ = redact_credentials(sim_text)
        except Exception:
            sim_text = new_content
        vec = self.embedder.encode_one(sim_text, is_query=False)
        new_r = self._bump_retention(dict(row))
        # #88：合并也会覆盖正文，同样留底。
        if normalize(new_content) != row["content_norm"]:
            self._snapshot(row, reason="merge")
        self.db.execute(
            "UPDATE memory SET content=?, content_norm=?, content_hash=?, tags=?, importance=?, "
            "embedding=?, embed_model=?, meta=?, revision=revision+1, updated_at=?, access_count=access_count+1, "
            "last_access_at=?, retention=? WHERE id=?",
            (
                new_content,
                normalize(new_content),
                content_hash(new_content),
                json.dumps(merged_tags, ensure_ascii=False),
                new_imp,
                pack(vec),
                self.embedder.name,
                json.dumps(merged_meta, ensure_ascii=False),
                now_iso(),
                now_iso(),
                new_r,
                mid,
            ),
        )
        self._index_fts(self._rowid(mid), normalize(sim_text))
        self.db.vec_delete(mid)
        self.db.vec_upsert(mid, pack(vec))
        self.db.oplog("merge", mid, {"source": source, "keep_longer": keep_longer})
        self.db.commit()
        self._vec_dirty = True
        return {"id": mid, "created": False, "reason": "near-duplicate-merged", "merged": True}
    def _neighbors(self, mid: str, *, limit: int = 8, min_weight: float = 0.2) -> list[dict[str, Any]]:
        """取邻居条目。

        2026-11-29：原来只查 content/kind/title，不看 state。库里有大量边连着已删记忆，
        结果是把已删内容当邻居拉回来、给它们分图扩展加分，白占 graph_cap_ratio 的配额，
        反而挤掉活条目（清库后实测 91.8% 的边是这种废边）。现在非 active 直接跳过。
        """
        # 2026-12-06（T-1205-184）：state 过滤必须下推到 SQL。
        # 原来只在 Python 层 continue 掉非 active，但 LIMIT 在过滤之前就执行了——
        # 全库 63.2% 的边指向已删/已归档条目，且它们堆在高权重端，
        # 于是 ORDER BY weight DESC LIMIT 6 经常取回来 6 条全死的边，
        # 这个种子就一条活邻居也拿不到（63 题实测 189 个种子里 26 个、13.8% 空手而归）。
        # 改成 JOIN memory 并在 WHERE 里要求 m.state='active'，让 LIMIT 数的是活边。
        rows = self.db.q(
            "SELECT e.source_id, e.target_id, e.relation, e.weight, e.evidence, "
            "CASE WHEN e.source_id=? THEN e.target_id ELSE e.source_id END AS other_id "
            "FROM edge e "
            "JOIN memory m ON m.id = CASE WHEN e.source_id=? THEN e.target_id ELSE e.source_id END "
            "WHERE (e.source_id=? OR e.target_id=?) AND e.invalidated_at IS NULL AND e.weight>=? "
            "AND m.state='active' "
            "ORDER BY e.weight DESC LIMIT ?",
            (mid, mid, mid, mid, min_weight, limit),
        )
        out = []
        for r in rows:
            other = self.db.q1("SELECT content, kind, title, state FROM memory WHERE id=?", (r["other_id"],))
            if not other:
                continue
            if other["state"] != "active":
                continue
            out.append(
                {
                    "other_id": r["other_id"],
                    "relation": r["relation"],
                    "weight": r["weight"],
                    "evidence": r["evidence"],
                    "other_content": other["content"][:300],
                    "other_kind": other["kind"],
                    "other_title": other["title"] or "",
                }
            )
        return out
    def _maybe_background_grow(self) -> None:
        need = self.s.grow_every_writes > 0 and self.writes_since_grow >= self.s.grow_every_writes
        if not need:
            return
        if not self._background_lock.acquire(blocking=False):
            return
        try:
            self.writes_since_grow = 0
            self.db.set_meta("writes_since_grow", "0")

            def _run():
                try:
                    res = self.grow(reason="auto-threshold")
                    log.info("auto-grow done: %s", {k: v for k, v in res.get("actions", {}).items()})
                except Exception as exc:
                    log.warning("auto-grow failed: %s", exc)
                finally:
                    self._background_lock.release()

            threading.Thread(target=_run, name="mnemo-grow", daemon=True).start()
        except Exception:
            self._background_lock.release()
            raise
    def _quick_dup_sim(self, text: str) -> tuple[float, str]:
        """只要「库里最像的那条有多像」，不跑整套检索（2026-12-07，T-334）。

        为什么另起一个：short_triage 每条候选都要查一次重，原来调的是完整 search()，
        四通道 RRF + 图扩散 + 权限过滤，实测 3.6 秒/条。一天新话两千多条、每轮上限 40，
        判得没有说得快，12-02 的话到今天还压在白板里。查重不需要那么多：
        问向量索引 top1 拿一个余弦就够，阈值本来就是 0.82。

        出任何错都退 (0.0, "")——宁可多放两条重复进去，也不能因为查重失败把整轮卡死。
        """
        try:
            qv = self.embedder.encode_one(text, is_query=True)
            rows = self.db.q(
                "SELECT memory_id, distance FROM vec_index "
                "WHERE embedding MATCH ? AND k = ? ORDER BY distance",
                (json.dumps([float(x) for x in qv]), 1),
            )
            if not rows:
                return 0.0, ""
            r = rows[0]
            # vec0 存的是欧氏距离、向量已归一化：d² = 2 − 2cos
            sim = 1.0 - float(r["distance"]) ** 2 / 2.0
        except Exception:
            return 0.0, ""
        title = ""
        try:
            row = self.db.q1("SELECT title FROM memory WHERE id=?", (r["memory_id"],))
            title = str((row or {}).get("title") or "")[:40]
        except Exception:
            pass
        return sim, title
    def _index_fts(self, rowid: int | None, norm_text: str) -> None:
        """字面索引。

        2026-11-28（A 方案）：fts 升级为 (content, questions) 两列。questions 存
        「这条记忆可能被怎么问」，由 questions.build_questions 从标题 + 标签 + 实体
        + 同义词组 + 类别口语词拼出来，让「你平时在什么软硬件环境里做开发」这种
        口语问句能命中正文里根本没出现过的词。

        三个调用点（remember / update / _merge_into）都在写库或改库之后紧跟着调用，
        所以这里按 rowid 从 memory 现取 title/tags/entities，拿到的必定是生效后的值；
        免去给每个调用点补参数，也避免 update 时用到改前的旧标签。
        老库若仍是单列，INSERT 三列会失败，自动退回只写 content，行为与改造前一致。
        """
        if not rowid:
            return
        qs = ""
        aliases: list[str] = []
        try:
            r = self.db.q1("SELECT title, content, tags, entities FROM memory WHERE rowid=?", (rowid,))
            if r:
                from .questions import build_questions, _declared_questions
                qs = build_questions(r["title"] or "", r["content"] or norm_text or "",
                                     r["tags"], r["entities"])
                # 2026-12-13（0.6.61）：自己声明的问法同时落 mem_alias 表，给 alias 通道用。
                # fts 那份是给 trigram 切词查的，这份是给「拿原句直接比」用的，两回事。
                # 2026-12-14：落表前必须过 plausible_phrase。原来这里不过滤，正文切片
                # （「**Q58 从…**」「875 条问法逐条调 score(phrase」）会直接进 hard 档，
                # 那一档有分数下限——脏问法等于把无关记忆顶到第一。回填脚本早就过滤了，
                # 写入路径漏了，所以每天还在新增。
                from .alias import plausible_phrase
                aliases = [p for p in _declared_questions(r["content"] or "")
                           if plausible_phrase(p)]
                # 2026-12-14：标题本身就是最好的问法。线上 2627 条活记忆里 772 条标题能过
                # 尺子，但只有 3 条进了 mem_alias —— 等于 alias 通道覆盖不到 3% 的记忆。
                # 标题一起落表（去重、过同一把尺子），hard 档才谈得上"拿原句直接比"。
                _t = (r["title"] or "").strip()
                if _t and plausible_phrase(_t) and _t not in aliases:
                    aliases.append(_t)
        except Exception as exc:                     # 生成失败不影响索引本身
            log.warning("questions build failed: %s", exc)
        try:
            mid_row = self.db.q1("SELECT id FROM memory WHERE rowid=?", (rowid,))
            # 2026-12-14：q1 返回的是 sqlite3.Row，不是 dict——原来写 `(mid_row or {}).get("id")`
            # 直接 AttributeError，被下面那个"老库没这张表"的兜底吞成一行 WARNING，
            # 结果 mem_alias（自己声明的问法）在每次写入时都没更新过。线上日志连着刷
            # `alias index failed: 'sqlite3.Row' object has no attribute 'get'` 就是这个。
            mid = str(mid_row["id"] or "") if mid_row else ""
            if mid:
                self.db.execute("DELETE FROM mem_alias WHERE mid=?", (mid,))
                for ph in aliases:
                    try:
                        self.db.execute("INSERT OR IGNORE INTO mem_alias(mid, phrase) VALUES(?,?)",
                                        (mid, ph))
                    except Exception:
                        pass
        except Exception as exc:                     # 老库没这张表时静默跳过
            log.warning("alias index failed: %s", exc)
        try:
            self.db.execute("DELETE FROM fts WHERE rowid=?", (rowid,))
            try:
                self.db.execute("INSERT INTO fts(rowid, content, questions) VALUES(?,?,?)",
                                (rowid, norm_text, qs))
            except Exception:
                self.db.execute("INSERT INTO fts(rowid, content) VALUES(?,?)", (rowid, norm_text))
        except Exception as exc:
            log.warning("fts index failed: %s", exc)
        # 2026-12-10（S4-6）：fts2 双写已删 —— 那条路径依赖一张从未真正存在过的表
        # （迁移 14 记了已应用、sqlite_master 里却没有），每次写入先抛 no such table
        # 再被关掉，属纯死码。词法换血（S5）之前不再保留它。
    def _touch(self, mid: str, source: str = "", policy: dict | None = None) -> None:
        try:
            row = self.db.q1(
                "SELECT kind, importance, access_count, retention, last_access_at, updated_at, created_at"
                " FROM memory WHERE id=?",
                (mid,),
            )
            if not row:
                return
            new_r = self._bump_retention(dict(row), policy)
            self.db.execute(
                "UPDATE memory SET access_count=access_count+1, last_access_at=?, retention=? WHERE id=?",
                (now_iso(), new_r, mid),
            )
            self.db.commit()
        except Exception as exc:
            log.warning("touch failed: %s", exc)
    def _touch_many(self, mids: list[str], policy: dict | None = None) -> None:
        """检索命中后的批量回血：一次 SELECT + 一批 UPDATE + 一次提交。

        单条 _touch 每次都要查一次 policy、开一次事务；检索一次命中 8 条就是 8 次，
        实测把平均耗时从 163ms 抬到 172ms。合并成一批后回落到基线附近。
        """
        mids = [m for m in mids if m]
        if not mids:
            return
        try:
            pol = policy if policy is not None else self.db.policy()
            hmap = half_life_map(pol)
            fallback = float(pol.get("half_life_days", self.s.half_life_days) or self.s.half_life_days)
            scale = pol.get("hit_bump_scale", 1.0)
            scale = 1.0 if scale is None else float(scale)
            now = datetime.now(timezone.utc)
            ts = now_iso()
            rows = self.db.q(
                "SELECT id, kind, importance, access_count, retention, last_access_at, updated_at, created_at"
                " FROM memory WHERE id IN (%s)" % ",".join("?" * len(mids)),
                tuple(mids),
            )
            for r in rows:
                d = dict(r)
                hl = half_life_for(d.get("kind"), hmap, fallback)
                new_r = round(climb(decayed(d, now, hl), int(d.get("access_count") or 0), scale), 6)
                self.db.execute(
                    "UPDATE memory SET access_count=access_count+1, last_access_at=?, retention=? WHERE id=?",
                    (ts, new_r, d["id"]),
                )
            self.db.commit()
        except Exception as exc:
            log.warning("touch_many failed: %s", exc)
    def _bump_retention(self, row: dict, policy: dict | None = None) -> float:
        """命中回血（M1）：先把已存 R 衰减到此刻，再加一个按命中次数递减的小增量。

        改之前 R 是从 last_access_at 往回算"满血"的，命中即等于把衰减清零，
        所以全库 R 永远在 0.99 以上。现在只有这一条路能让 R 上升，且上不封顶不了 1.0。
        """
        pol = policy if policy is not None else self.db.policy()
        hl = half_life_for(
            row.get("kind"),
            half_life_map(pol),
            float(pol.get("half_life_days", self.s.half_life_days) or self.s.half_life_days),
        )
        cur = decayed(dict(row), datetime.now(timezone.utc), hl)
        scale = pol.get("hit_bump_scale", 1.0)
        scale = 1.0 if scale is None else float(scale)
        return round(climb(cur, int(row.get("access_count") or 0), scale), 6)
    def backfill_embeddings(self, limit: int | None = None) -> int:
        """补齐/刷新向量：模型换代、导入旧库、或扩展重建后都靠它对齐。

        limit（2026-12-12 S21）：换向量模型时是全库重编码，14k 条一次性塞给 ONNX
        会把内存顶到几百 MB（NAS 上直接 OOM）。给个上限让调用方分批跑。
        """
        # 2026-12-11（T4）：原来只有 (embedding IS NULL OR embed_model != ?)。
        # embed_model 为 NULL 时 `NULL != 'x'` 求值是 NULL（不是 true），
        # 这一整批条**永远不被重编码、也不报错** —— 实测 3957 条跑完"写入 0 条"。
        # 换模型/导入旧库都可能留下 NULL，必须显式判一次。
        sql = ("SELECT id, content, embedding, embed_model FROM memory WHERE state!='deleted' AND "
               "(embedding IS NULL OR embed_model IS NULL OR embed_model != ?)")
        args: tuple[Any, ...] = (self.embedder.name,)
        if limit:
            sql += " LIMIT ?"
            args = (self.embedder.name, int(limit))
        rows = self.db.q(sql, args)
        if not rows:
            return 0
        texts = [r["content"] for r in rows]
        vecs = self.embedder.encode(texts)
        # 2026-12-12（S22）：线上向量模型断线时 Embedder 会返回全零向量（不抛异常，
        # 免得整条链路 500）。这里必须看 last_error：把零向量当"编好了"写进库，
        # 这批记忆就永远搜不到，而且 embed_model 字段还标着新模型，谁也发现不了。
        if getattr(self.embedder, "last_error", ""):
            log.warning("backfill 中止：向量模型不可用（%s），本批 %d 条未写入",
                        self.embedder.last_error, len(rows))
            return 0
        with self._lock:
            for row, vec in zip(rows, vecs):
                blob = pack(l2norm(np.asarray(vec, dtype=np.float32)))
                self.db.execute("UPDATE memory SET embedding=?, embed_model=? WHERE id=?", (blob, self.embedder.name, row["id"]))
                self.db.vec_upsert(row["id"], blob)
            self.db.commit()
            self._vec_dirty = True
        return len(rows)
    def _model_triage_call(self, batch: list[dict[str, Any]], _timeout_ms: int = 60000) -> dict[int, tuple[str, str, str, str]] | None:
        """白板分诊的模型判定（2026-11-29「待审池模型定」，主人决定 2/4：模型定、按轮提炼）。

        2026-11-30（主人：「分流靠词表，换个说法就漏」）：从 keep/drop 两档改成三分类——
        knowledge（知识，进待审提炼）/ instruction（要干的活，直接落库）/ chatter（碎话，丢）。
        起因是词表兜不住：「MAGPIE 里面QQ那个路由组给她用」里的「给她用」不在动词表，
        当场被当碎话写进 inbox；「就这个啊 下次要有自己的判断」同理。
        词表现在只做兜底（模型没配置/超时/解析失败时仍按词表判指令）。

        直连容器 env 的 MNEMO_LLM_URL/MNEMO_LLM_MODEL/MNEMO_LLM_KEY，一次判一批（≤20 条），
        返回 {short_id: (verdict, kind, reason)}。没配置模型、网络、解析任何一环
        出错都返回 None，调用方整体回落规则路径。写法参照 _live_judge.llm_verdict，
        但不 import judge——store 在 judge 的引用链上，防循环引用。
        """
        # 2026-12-12（S21）：原来直读 os.environ —— 面板在 /data/llm.json 里换了模型，
        # 分诊这一路却还拿着部署时的旧地址，表现为"换了模型只有一部分模块变聪明"。
        # 统一改成读 settings（四个模块共享同一个实例，面板改完立刻生效）。
        url = (self.s.llm_url or "").rstrip("/")
        model = self.s.llm_model or ""
        key = self.s.llm_key or ""
        # 2026-11-30：原来写死 4 秒，一批 18 条 + 1500 token 输出根本跑不完，
        # 每次 TimeoutError → 整批回落规则路径 → 碎话全进待审池。
        # 实测 18:08 那批 18 条就是这样堆出 19 条 pending 的。
        # 改成可配（默认 12 秒，与判官 MNEMO_JUDGE_TIMEOUT_MS 对齐）。
        # 2026-12-03：实测同一模型 1 条 2.6s / 8 条 9.0s / 24 条 16.3s，12 秒配 20 条
        # 必然超时，日志里连续三批 30/53/30 条全回落规则路径 —— 这是待审池 93 条积压的根因。
        # 2026-12-03 二次实测（同样是 deepseek-v4.1-flash-max）：3 条 6.6s / 5 条 5.9s / 10 条 21.0s。
        # 耗时不是线性的，输出越长越慢；而网关同时还在服务侧栏的写入请求，峰时会排队。
        # 所以 30 秒配 10 条仍然被打回 TimeoutError（12-03 12:06、12:09 两轮日志实证）。
        # 现在：批量交调用方压到 6 条，超时 60 秒（12-03 再测：6 条长句 19.6s / 18.8s，
        # 给三倍余量）。单批仍失败也不再连坐，_model_triage_verdicts 会砍半重试。
        _timeout = max(1.0, float(os.environ.get("MNEMO_TRIAGE_TIMEOUT_MS", str(_timeout_ms))) / 1000.0)
        if not url or not model or not batch:
            return None
        _sys = "你在替私人记忆库给白板流水做分诊，只输出 JSON，不输出任何解释文字。"
        _prompt = """下面是白板上的流水，逐条编号。每行开头方括号里标了**说话人**。
**先看清说话人是谁，这决定话里的「我」指谁**（2026-12-07 T-354 加的，吃过亏）：
  · [主人]：这是记忆库的主人，他嘴里的「我」就是主人自己。
  · [群友 一串数字]：是群里另一个人的话。他嘴里的「我」是他自己，**不是主人，也不是你**。
群友的话只有这三种情况才配进 knowledge：
  ① 他在给助手立一条以后都算数的规矩（「以后群里别随便报数」）；
  ② 他说了一条关于主人或助手的确切事实，而且紧接着助手的回复里认可过；
  ③ 他自己报了可核对的硬信息（群号、设备型号、网址），没有歧义。
群友抢名号、起外号、开玩笑、自吹自擂——「我就是大肥鱼」「这画照着我画的」「小羊鱼这名字我不认」这类，**一律 chatter**，绝不能记成主人或你自己的设定。
把每一条分到三类之一：
knowledge：关于主人本人的生活事实、偏好习惯、长期决定、项目/设备/工作背景、经验教训，值得进长期记忆的；
instruction：交给助手去办的一次性活（改、加、删、查、优化、发给我、换一个、要它怎样……），办完就完，不需要一直记着；
chatter：寒暄应答、临时状态、过程性抱怨、对助手的即时评价、纯技术参数细节，不用留的。
**特别注意**：一句话即使看起来像"要办的活"，只要它同时立了一条**以后都算数的规矩**，就归 knowledge，不要归 instruction。判断依据是有没有这些信号：
  · 不许 / 不要 / 别 / 一律 / 统一 / 每次 / 以后 / 永远 / 默认 / 全部 / 所有 / 都
  · 明确否定项（"不要装C盘"）、明确的固定落点（"装 D盘 AI 目录"）
  · 定期发生的事（"每个月""每天""每周"）
例：「帮我把这个装上」= instruction；「以后都装 D盘 AI，不许装C盘」= knowledge。
例：「建个定时任务每月清截图」= knowledge，因为它是一条长期规矩，不只是这一次的活。
knowledge 再给 kind，从 fact/preference/event/insight/procedure/note/identity 里选一个；instruction 的 kind 一律写 note。
identity 专指「她自己是谁、长什么样、怎么说话」这类角色设定，只有出自主人或她自己之口才能给。
**再给每条一个 title**：写成人能直接照着做的一句话，不超过 18 个字。只留规矩或事实本身，把当时的火气、抱怨、重复强调（"说过好多次了""莫名其妙"）全去掉。
  · 原话「图片要发的符合当时场景。你这个发的莫名其妙。说过好多次了啊」→ title「发图必须贴合当轮语境」
  · 原话「把官方 Codex 装上 不要装C盘 装 D:\\AI 里面 不要动C盘文件」→ title「软件一律装 D:\\AI，不动 C 盘」
  · 原话「建立一个定时任务，每个月清理一次F:\我的截图 目录下，存放时间超过1个月的无用文件」→ title「每月清一次 我的截图 里超一个月的旧文件」
  · 原话「根本目的就是制造男女对立，破坏社会稳定」→ title「挑男女对立的文章见一次拉黑」
  · 原话「[群友 3469608792] 我是大肥鱼呀，这窝里的老住户」→ chatter，title 留空（群友在抢名号）
chatter 的 title 一律写空字符串。
只输出 JSON 数组，不要解释、不要代码块：
[{"i":1,"verdict":"knowledge","kind":"preference","title":"发图必须贴合当轮语境","reason":"不超过20字"},{"i":2,"verdict":"instruction","kind":"note","title":"","reason":"不超过20字"}]

{lines}"""
        # 2026-12-07 T-354：原来固定写「下面是主人说过的话」，等于一开始就认定全是他说的。
        # 实测群里那批「我是大肥鱼」「蓝头发蓝尾巴」是群友的话，被当成了她的角色设定，
        # 判官还编出过「白名单加老婆QQ」——根本没这个事实。
        # 现在每行把 talker 带上，让判官自己分。
        def _who(_t: object) -> str:
            _t = str(_t or "").strip()
            return "主人" if (not _t or _t == "owner") else ("群友 " + _t)

        lines = "\n".join(
            "%d. [%s] %s" % (i + 1, _who(it.get("talker")),
                             " ".join(str(it.get("content") or "").split())[:300])
            for i, it in enumerate(batch)
        )
        payload = {
            "model": model,
            "temperature": 0,
            "max_tokens": 1500,
            "messages": [{"role": "system", "content": _sys},
                         {"role": "user", "content": _prompt.replace("{lines}", lines)}],
        }
        # 注意：prompt 里有 JSON 花括号示例，不能用 str.format（会把 {"i":1} 当占位符），
        # 用 replace 填 {lines}。2026-11-29 首次部署就在这里炸过 KeyError: '"i"'。
        try:
            # 2026-12-14：走 llmfallback。分诊是白板写入的必经环节，主模型 429 时
            # 同轮换候选，别整批回落规则路径（那会把碎话全推进待审池）。
            body = llm_post(self.s, payload, timeout=_timeout)
            text = (body.get("choices") or [{}])[0].get("message", {}).get("content", "") or ""
            # 2026-12-05（B-174）：贪婪正则会把两段数组一起吞，改稳健提取。
            arr = _extract_json_array(text)
            if not arr:
                n = getattr(self, "_triage_parse_fail", 0) + 1
                self._triage_parse_fail = n
                log.warning("short_triage judge parse_fail n=%d len=%d head=%r",
                            n, len(text), text[:120])
                return None
        except Exception as exc:  # 网络/超时/解析失败都保守：整体回落规则路径
            log.info("short_triage model judge skipped (%s: %s)", type(exc).__name__, exc)
            return None
        out: dict[int, tuple[str, str, str]] = {}
        for i, it in enumerate(arr):
            try:
                _idx = int(it.get("i"))
                verdict = str(it.get("verdict") or "").strip().lower()
                # 兼容旧两档写法：keep 归知识，drop 归碎话，别因为换了词就整批作废
                if verdict in ("keep", "knowledge", "fact", "preference", "event",
                               "insight", "procedure", "note"):
                    verdict = "knowledge"
                elif verdict in ("instruction", "task", "todo", "action"):
                    verdict = "instruction"
                elif verdict in ("drop", "chatter", "junk", "ignore", "noise"):
                    verdict = "chatter"
                if _idx < 1 or _idx > len(batch) or verdict not in (
                        "knowledge", "instruction", "chatter"):
                    continue
                kind = str(it.get("kind") or "").strip().lower()
                if verdict == "instruction":
                    kind = "note"
                elif kind not in ("fact", "preference", "event", "insight",
                                  "procedure", "note"):
                    kind = ""
                # 2026-12-07（T-349）：判官多产一个 title —— 人话版的一行规矩。
                # 原来入库标题是 body_txt[:40] 硬截，带满当时的火气，检索时全是噪音。
                _title = " ".join(str(it.get("title") or "").split())[:40]
                out[int(batch[_idx - 1]["id"])] = (
                    verdict, kind, str(it.get("reason") or "").strip()[:60], _title)
            except Exception:
                continue
        return out
    def _model_triage_verdicts(self, batch: list[dict[str, Any]]) -> dict[int, tuple[str, str, str, str]] | None:
        """带二分重试的判官入口（2026-12-03）。

        为什么要有这层：原来一批失败就整批作废，一条长句拖死 5 条能判的，
        上层还顺手把之前成功的批次一起清空 —— 一次抖动就退回纯词表。
        现在失败就砍半再试，两半各自独立；真判不了的才交回规则路径。
        代价是最坏 1+2+4 次调用，但只在失败路径上付出，正常情况仍是 1 次。
        """
        res = self._model_triage_call(batch)
        if res is not None:
            return res
        if len(batch) < 4:
            return None
        mid = len(batch) // 2
        out: dict[int, tuple[str, str, str, str]] = {}
        for part in (batch[:mid], batch[mid:]):
            r = self._model_triage_call(part)
            if r:
                out.update(r)
        if not out:
            return None
        log.info("short_triage judge retry after split: %d/%d recovered",
                 len(out), len(batch))
        return out
    def _ensure_triage_col(self) -> None:
        cls = type(self)
        if cls._triage_col_ready:
            return
        for sql in (
            "ALTER TABLE short_talk ADD COLUMN triage_at TEXT",
            "CREATE INDEX IF NOT EXISTS idx_short_triage ON short_talk(triage_at)",
        ):
            try:
                self.db.execute(sql)
                self.db.commit()
            except Exception:
                pass
        cls._triage_col_ready = True
    @classmethod
    def _looks_like_instruction(cls, body: str) -> bool:
        s = (body or "").strip()
        if not (cls._INSTR_MIN <= len(s) <= cls._INSTR_MAX):
            return False
        if "？" in s or "?" in s:
            return False
        if cls._INSTR_Q_HEAD.match(s):
            return False
        if any(w in s for w in cls._INSTR_Q_MID):
            return False
        # 2026-12-07（T-361）：短句纯禁令是规矩，不是活，别吞。
        # 实测 400 条主人说的话里 113 条（28%）被判成"要干的活"只留白板不进库，
        # 其中「不要乱发图片」「不要装C盘」这种纯禁令也在里面 —— 这些都是最该记住的规矩。
        # 判法刻意保守三件同时成立才放行：开头就是禁令、整句不超过 20 字、
        # 里面没有具体动作对象（装/改/加/删…）。带动作的「把Codex装上 不要装C盘」
        # 仍然按活办 —— 那句话有两个意思，只当规矩会丢掉要干的活。
        if len(s) <= 20 and cls._INSTR_BAN_HEAD.match(s) \
                and not cls._INSTR_ACT.search(s):
            return False               # 交给判官，由它定这是规矩还是碎话
        return any(v in s for v in cls._INSTR_VERBS)
    @classmethod
    def _looks_like_question(cls, body: str) -> bool:
        s = (body or "").strip()
        if not s:
            return False
        if s.endswith(("？", "?")):
            return True
        if len(s) > 40:
            return False
        return bool(cls._Q_WORDS.search(s))
