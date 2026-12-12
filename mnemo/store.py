# S1（T-429 P2-3）：模块前缀（导入/常量/26 个顶层函数）已搬到 mnemo/storekit.py，
# 这里星号导入保持既有符号可见性，类定义原样保留。
from __future__ import annotations

# 2026-12-11（R2）：三个最常被问"这名字哪来的"的符号显式声明一次，
# 别让读者以为它们是从 storekit 业务代码里长出来的。
import json  # noqa: F401
import time  # noqa: F401
from pathlib import Path  # S21：换向量模型后要走 embed_dir 这个具体目录
from typing import Any  # noqa: F401

from .storekit import *  # noqa: F401,F403
from .policy_defaults import DEFAULT_POLICY
from .short_ops import ShortMixin
from .search_ops import SearchMixin
from .write_ops import WriteMixin
from .maint_ops import MaintMixin
class MemoryStore(ShortMixin, SearchMixin, WriteMixin, MaintMixin):
    def __init__(self, settings: Settings):
        self.s = settings
        settings.ensure_dirs()
        self.db = Database(settings.db_path, settings.embed_dim)
        # 2026-12-12（S21）：面板换过向量模型时走 embed_dir（那一个具体模型目录），
        # 没换过就是 model_dir，行为和以前完全一致。
        self.embedder = Embedder(
            Path(getattr(settings, "embed_dir", "") or settings.model_dir),
            settings.embed_backend, settings.embed_dim,
            http={"base": getattr(settings, "embed_http_base", ""),
                  "key": getattr(settings, "embed_http_key", ""),
                  "model": getattr(settings, "embed_http_model", "")})
        # 大模型第二路（2026-11-27）：只用于对候选重排，不参与召回。
        # 默认关。要开就设 MNEMO_LARGE=1，且模型目录（默认 <models>/bge-large-zh-v1.5）
        # 里得有 model_quantized.onnx + tokenizer.json。加载失败就静默关掉，检索照旧。
        self.large = None
        if _truthy(os.environ.get("MNEMO_LARGE", "0")):
            ldir = os.environ.get("MNEMO_LARGE_DIR") or os.path.join(
                str(settings.model_dir), "bge-large-zh-v1.5")
            if os.path.isdir(ldir):
                rr = LargeReranker(ldir, int(os.environ.get("MNEMO_LARGE_DIM", "1024") or 1024))
                self.large = rr if rr.ready else None
            else:
                log.warning("MNEMO_LARGE=1 but model dir missing: %s", ldir)
        self._lock = threading.RLock()
        self._vec_cache: dict[str, Any] = {}
        self._vec_dirty = True
        self._grow_lock = threading.Lock()
        self._gc_lock = threading.Lock()
        self.writes_since_grow = int(self.db.get_meta("writes_since_grow", "0") or 0)
        self._init_policy()
        self._background_lock = threading.Lock()

    # =============================================================== 初始化
    def _init_policy(self) -> None:
        defaults = dict(DEFAULT_POLICY)
        # 11 个部署参数：值来自 Settings（环境变量/配置文件），与代码常量分开
        defaults.update({
            "half_life_days": self.s.half_life_days,
            "cold_threshold": self.s.cold_threshold,
            "archive_threshold": self.s.archive_threshold,
            "purge_threshold": self.s.purge_threshold,
            "retention_days": self.s.retention_days,
            # 2026-12-10：默认关。到 retention_days 且分极低时只归档，不真删（不可恢复）。
            # 要恢复老行为（到点真删）就 PUT /v1/policy/retention_purge?value=true。
            "retention_purge": self.s.retention_purge,
            "tombstone_days": self.s.tombstone_days,
            "max_active": self.s.max_active,
            "immunity_importance": self.s.immunity_importance,
            "immunity_access": self.s.immunity_access,
            "grow_cluster_threshold": self.s.grow_cluster_threshold,
        })
        existing = self.db.policy()
        for k, v in defaults.items():
            if k not in existing:
                self.db.set_policy(k, v, note="default")

    def warmup(self) -> dict[str, Any]:
        """启动自检：补嵌入、补索引、跑一次轻量遗忘（不落库），保证重启后状态一致。"""
        info = {"backfilled": 0, "vec_rows": 0}
        info["backfilled"] = self.backfill_embeddings()
        if self.db.vec_ready:
            info["vec_rows"] = self.db.vec_rebuild()
        info["gc_dryrun"] = self.gc(apply=False).get("summary", {})
        return info

    # =============================================================== 写入

    # 2026-12-07（T-296）：近期真实问句缓存，供入库闸「别抄问句」用。10 分钟一刷。
    _QRY_CACHE: dict[str, Any] = {"ts": 0.0, "items": []}




    # 2026-11-27（C04b）：算相似度 / 建字面索引的材料统一入口——原话优先，没有原话退回改写稿。
    # remember 与 _merge_into 里已各自内联同一逻辑（见 C04），这里给 update() 和 judge._merge 复用，
    # 免得"改一条记忆"或"判官合并"之后材料悄悄退回改写稿（补了正门却留着侧门）。
    # 只影响向量与 fts，content / content_norm 列不受影响。

    def history(self, mid: str, limit: int = 20) -> list[dict[str, Any]]:
        """读某条记忆的正文历史版本，最新在前。"""
        limit = max(1, min(int(limit or 20), 100))
        rows = self.db.q(
            "SELECT revision, title, content, tags, meta, state, scope, kind, importance,"
            " valid_from, valid_to, superseded_by, archived_at, reason"
            " FROM memory_history WHERE mid=? ORDER BY revision DESC, id DESC LIMIT ?",
            (mid, limit))
        return [dict(r) for r in rows]







    # =============================================================== 读取
    def get(self, mid: str, touch: bool = True) -> dict[str, Any] | None:
        row = self.db.q1("SELECT * FROM memory WHERE id=?", (mid,))
        if not row:
            return None
        out = _to_dict(row)
        out.pop("embedding", None)
        out.pop("embedding_large", None)  # 2026-12-05 W1-#105：大向量同为 bytes，MCP memory_get 漏剔会 500
        # 2026-12-07 T-403：全库 15192 条边挂在已删记忆上（作为起点 7758、终点 7434），
        # 这里原来只挡 invalidated_at，已删邻居的正文照样被带出来，看单条详情时
        # 会冒出"早就删掉的话"。图谱扩展那处（活邻居种子）早已加了 m.state='active'，
        # 唯独详情这一条路漏了同一道闸，补上。
        edges = self.db.q(
            "SELECT e.*, m.content AS other_content, m.kind AS other_kind FROM edge e "
            "JOIN memory m ON m.id = CASE WHEN e.source_id=? THEN e.target_id ELSE e.source_id END "
            "WHERE (e.source_id=? OR e.target_id=?) AND e.invalidated_at IS NULL "
            "AND m.state='active' "
            "ORDER BY e.weight DESC LIMIT 30",
            (mid, mid, mid),
        )
        out["edges"] = [_to_dict(e) for e in edges]
        if touch:
            self._touch(mid)
        return out

    def list_memories(
        self,
        *,
        scope: str | None = None,
        kind: str | None = None,
        state: str | None = "active",
        limit: int = 50,
        offset: int = 0,
        order: str = "updated_at",
    ) -> dict[str, Any]:
        where, params = self._where(scope=scope, kinds=[kind] if kind else None, state=state)
        total = self.db.q1(f"SELECT count(*) AS n FROM memory WHERE {where}", params)["n"]
        rows = self.db.q(
            f"SELECT id, kind, scope, title, substr(content,1,300) AS content, tags, importance, state, "
            f"source, "
            f"retention, created_at, updated_at, last_access_at, access_count, pinned FROM memory "
            f"WHERE {where} ORDER BY {order} DESC LIMIT ? OFFSET ?",
            params + [limit, offset],
        )
        return {"total": total, "items": [_to_dict(r) for r in rows]}


    # =============================================================== 检索

    def get_imprint(self, uid: str) -> dict[str, Any] | None:
        """按人取"对 TA 的印象"（2026-12-03 分域注入用，仿 naturel_gpt 的 chat_impression）。

        设计：印象不是逐条历史，是攒够若干句之后总结成的一段话；每条人只保留最新一份，
        存在 scope='imprint'，标题固定 "印象·<uid>"。写入走普通 /v1/write（同 uid 重写
        会产生新行，这里按 updated_at 取最新），所以不需要为它单独开表或开接口。
        """
        if not uid:
            return None
        rows = self.db.q(
            "SELECT id, content, updated_at FROM memory "
            "WHERE scope='imprint' AND title=? AND state!='deleted' "
            "ORDER BY updated_at DESC LIMIT 1",
            ("印象·" + str(uid),),
        )
        if not rows:
            return None
        r = rows[0]
        body = (r["content"] or "").strip()
        if not body:
            return None
        return {"id": r["id"], "body": body, "updated_at": r["updated_at"]}




    # =============================================================== 内部：索引
    def _rowid(self, mid: str) -> int | None:
        row = self.db.q1("SELECT rowid FROM memory WHERE id=?", (mid,))
        return int(row["rowid"]) if row else None
















    _SEL_COLS: dict = {}




    # =============================================================== 内部：写入关联



    # =============================================================== 自我升级

    # =============================================================== 服务端统一召回
    @staticmethod
    def snippet(text: str, n: int = 60) -> str:
        s = " ".join((text or "").split())
        return s if len(s) <= n else s[: n - 1] + "…"


    # =============================================================== 反馈闭环



    # =============================================================== 冲突裁决
    def list_conflicts(self, status: str | None = "pending", limit: int = 50) -> dict[str, Any]:
        where = "status=?" if status else "1=1"
        params: list[Any] = [status] if status else []
        total = self.db.q1(f"SELECT count(*) AS n FROM conflict WHERE {where}", params)["n"]
        rows = self.db.q(
            f"SELECT * FROM conflict WHERE {where} ORDER BY ts DESC LIMIT ?", params + [limit]
        )
        return {"total": total, "items": [_to_dict(r) for r in rows]}

    def resolve_conflict(self, cid: str, action: str = "keep_old", *, by: str = "") -> dict[str, Any]:
        row = self.db.q1("SELECT * FROM conflict WHERE id=?", (cid,))
        if not row:
            raise KeyError(cid)
        if action not in ("keep_old", "accept_new", "dismiss"):
            raise ValueError("action must be keep_old|accept_new|dismiss")
        ts = now_iso()
        new_id, old_id = row["new_id"], row["old_id"]
        with self._lock:
            if action == "keep_old":
                self.db.execute(
                    "UPDATE memory SET state='superseded', updated_at=? WHERE id=?", (ts, new_id)
                )
                self.db.execute(
                    "UPDATE memory SET state='active', superseded_by=NULL, valid_to=NULL, retention=1.0, "
                    "updated_at=? WHERE id=?", (ts, old_id),
                )
                self.db.execute(
                    "UPDATE edge SET invalidated_at=? WHERE source_id=? AND relation='supersedes'",
                    (ts, new_id),
                )
            elif action == "dismiss":
                self.db.execute(
                    "UPDATE memory SET state='active', superseded_by=NULL, valid_to=NULL, updated_at=? WHERE id=?",
                    (ts, old_id),
                )
            self.db.execute(
                "UPDATE conflict SET status='resolved', resolved_at=?, resolved_by=?, resolution=? WHERE id=?",
                (ts, by, action, cid),
            )
            self.db.oplog("conflict_resolve", cid, {"action": action, "old": old_id, "new": new_id}, actor=by)
            self.db.commit()
            self._vec_dirty = True
        return {"conflict_id": cid, "action": action, "old": old_id, "new": new_id}

    # =============================================================== 维护入口（委托）





    # ---------------------------------------------------------------- 事实层（P1-B）
    def _bg_extract_profile(self, mid: str, content: str, shadow: bool = False) -> None:
        # 后台线程没有“请求结束”这个收口点，必须自己收尾。这里原来最后一句是
        # oplog 写入且不提交，线程一退出，事务就永久挂在共享连接上 —— 正是
        # 2026-11-24 那把“服务自己能读写、外部进程全写不进”的锁的现场。
        try:
            try:
                facts = mprofile.extract_facts(self.s, content)
            except Exception as exc:
                log.info("profile extract skipped: %s", exc)
                return
            if shadow:
                # 影子模式：只留证据，不动事实表。要转正就看这份日文件里
                # 抽得准不准，准了再把 profile.extract 改成 on。
                self._shadow_dump(mid, content, facts)
                return
            for f in facts:
                try:
                    mprofile.upsert(
                        self.db, f["s"], f["a"], f["v"],
                        unit=f.get("u", ""), source_id=mid, source_kind="extract", confidence=0.75,
                    )
                except Exception as exc:
                    log.info("profile upsert failed: %s", exc)
            if facts:
                try:
                    self.db.oplog("profile_extract", mid, {"n": len(facts)}, actor="extract")
                except Exception:
                    pass
        finally:
            self.db.settle("bg_extract_profile")


    # ---------------------------------------------------------------- 摄取分块（P1-C）



    def profile_upsert(
        self,
        subject: str,
        attr: str,
        value: str,
        unit: str = "",
        valid_from: str = "",
        source_id: str = "",
        confidence: float = 0.8,
    ) -> dict[str, Any]:
        return mprofile.upsert(
            self.db, subject, attr, value,
            unit=unit, valid_from=valid_from, source_id=source_id, confidence=confidence,
        )

    def profile_list(self, subject: str = "", limit: int = 100) -> list[dict[str, Any]]:
        if subject:
            rows = self.db.q(
                "SELECT * FROM profile WHERE subject_key LIKE ? ORDER BY updated_at DESC LIMIT ?",
                ("%" + mprofile.norm(subject) + "%", limit),
            )
        else:
            rows = self.db.q("SELECT * FROM profile ORDER BY updated_at DESC LIMIT ?", (limit,))
        return [dict(r) for r in rows]


    # =============================================================== 可迁移性：导出/导入


    # =============================================================== inbox（写入闸的收件箱）
    def inbox_list(self, status: str | None = "pending", limit: int = 100) -> dict[str, Any]:
        """闸拦下来的条目。status=None 表示全部。"""
        limit = max(1, min(int(limit), 500))
        pol = self.db.policy()
        ttl = int(pol.get("inbox_ttl_days", 30) or 30)
        if status:
            rows = self.db.q("SELECT * FROM inbox WHERE status=? ORDER BY ts DESC LIMIT ?", (status, limit))
        else:
            rows = self.db.q("SELECT * FROM inbox ORDER BY ts DESC LIMIT ?", (limit,))
        counts = {r["status"]: r["n"] for r in self.db.q("SELECT status, count(*) AS n FROM inbox GROUP BY status")}
        return {"ttl_days": ttl, "counts": counts, "items": [dict(r) for r in rows]}

    def inbox_promote(self, ids: list[str]) -> dict[str, Any]:
        """人工确认后捞回主库。走 remember(force=True)，绕过闸——这里已经有人背书。"""
        out: list[dict[str, Any]] = []
        for iid in ids:
            r = self.db.q1("SELECT * FROM inbox WHERE id=?", (iid,))
            if not r:
                out.append({"id": iid, "ok": False, "reason": "not-found"})
                continue
            if r["status"] == "promoted" and r["promoted_id"]:
                out.append({"id": iid, "ok": True, "memory_id": r["promoted_id"], "reason": "already-promoted"})
                continue
            # 2026-12-07（T-355）：待审池里明明存着判官给的 kind / title，
            # 还有 T-354 加的 talker，原来一个都不往下传 —— remember 拿到 kind=None
            # 只能自己重猜，标题退回正文前 40 字。实测捞回 15 条全是硬截标题、
            # 类目全错（她的自述被判成 fact），根子就在这一行。
            _m: dict = {}
            try:
                _m = json.loads(dict(r).get("meta") or "{}")
            except Exception:
                _m = {}
            _kind = str(_m.get("kind") or "").strip() or None
            _title = str(_m.get("title") or "").strip()
            _meta: dict = {"promoted_from": iid}
            for _k in ("talker", "short_id", "said_at", "client", "nearest_sim"):
                _v = _m.get(_k)
                if _v not in (None, ""):
                    _meta[_k] = _v
            # T7（2026-12-11）：来源留痕。待审条 meta 里本来就带着 short_id（就是
            # short_talk 的行号，原话就在那行），可这一层从来没往下传，于是 promoted
            # 记忆的 quote / source_ids 全是空。这里按 short_id 回查原话当 quote，
            # 行号写进 source_ids；查不到（被归档/清掉）就不传，宁可空着也不编。
            _quote = ""
            _src: list = []
            try:
                _sid = (_m or {}).get("short_id")
                if _sid not in (None, ""):
                    _sid_i = int(_sid)
                    _raw = self.db.q1(
                        "SELECT content FROM short_talk WHERE id=?", (_sid_i,))
                    if not _raw:
                        _raw = self.db.q1(
                            "SELECT content FROM short_archive WHERE id=?", (_sid_i,))
                    _src = [_sid_i]
                    if _raw is not None:
                        # q1 返回 sqlite3.Row，没有 .get()，只能下标取
                        _txt = _raw["content"]
                        if _txt:
                            _quote = str(_txt)
            except Exception as exc:
                log.warning("inbox_promote 取原话失败：%r", exc)
            res = self.remember(
                r["content"], kind=_kind, scope=r["scope"] or "default",
                title=_title,
                source=r["source"] or "inbox", actor="inbox-promote",
                meta=_meta, dedupe=True, force=True,
                quote=_quote, source_ids=_src,
            )
            self.db.execute(
                "UPDATE inbox SET status='promoted', reviewed_at=?, promoted_id=? WHERE id=?",
                (now_iso(), res.get("id"), iid),
            )
            self.db.commit()
            out.append({"id": iid, "ok": True, "memory_id": res.get("id"), "created": res.get("created")})
        return {"promoted": sum(1 for x in out if x.get("ok")), "results": out}

    def inbox_drop(self, ids: list[str]) -> dict[str, Any]:
        ts = now_iso()
        with self.db.lock:
            for iid in ids:
                self.db.execute("UPDATE inbox SET status='dropped', reviewed_at=? WHERE id=?", (ts, iid))
            self.db.commit()
        return {"dropped": len(ids)}

    def inbox_expire(self, *, apply: bool = False) -> dict[str, Any]:
        pol = self.db.policy()
        ttl = int(pol.get("inbox_ttl_days", 30) or 30)
        cutoff = (datetime.now(timezone.utc) - timedelta(days=ttl)).strftime("%Y-%m-%dT%H:%M:%SZ")
        n = self.db.q1("SELECT count(*) AS n FROM inbox WHERE status='pending' AND ts < ?", (cutoff,))["n"]
        if apply and n:
            self.db.execute(
                "UPDATE inbox SET status='expired', reviewed_at=? WHERE status='pending' AND ts < ?",
                (now_iso(), cutoff),
            )
            self.db.commit()
        return {"candidate": n, "expired": n if apply else 0, "cutoff": cutoff, "ttl_days": ttl}

    def inbox_reap_dups(self, *, apply: bool = True, days: int = 30,
                        limit: int = 300) -> dict[str, Any]:
        """结掉「内容其实已经在库里」的变更日志待审条（2026-12-04）。

        病灶：edgeever 同步器把长文档按段投递，gate.is_changelog 判成 changelog 后
        一律挂 inbox 等人审。同一批内容早已通过 edgeever_ingest 正式入库（doc + 补块），
        于是 inbox 一天涨 271 条、无人审、只涨不清 —— 违反锁死第 10 条
        「写进 pending 的东西必须有消费者」。

        判据保守：取内容去掉开头【小标题】后的前 24 字，去 memory.content 里 LIKE，
        命中才算「已在库」。命中不了的（可能是还没入库的新信息、或拼接过的段落）一律留着。

        坑：特征串**不能先去空白再取**。memory.content 里带换行和空格，
        拿去了空白的串去 LIKE 永远匹配不上，实测会把 252 条真重复认成 27 条。
        """
        import re as _re
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        rows = self.db.q(
            "SELECT id, content FROM inbox WHERE status='pending' "
            "AND gate_reason IN ('changelog','board-expiring') AND ts > ? "
            "ORDER BY ts DESC LIMIT ?", (cutoff, limit))
        _pfx = _re.compile(r"^【[^】]{0,60}】")
        dup: list[str] = []
        keep = 0
        for r in rows:
            core = _pfx.sub("", (r["content"] or "").strip())[:24]
            if len(core) < 8:
                keep += 1
                continue
            hit = self.db.q1(
                "SELECT count(*) AS n FROM memory WHERE content LIKE ? LIMIT 1",
                ("%" + core + "%",))["n"]
            if hit:
                dup.append(r["id"])
            else:
                keep += 1
        if apply and dup:
            ts = now_iso()
            with self.db.lock:
                for iid in dup:
                    self.db.execute(
                        "UPDATE inbox SET status='dropped', reviewed_at=?, "
                        "gate_reason=COALESCE(gate_reason,'') || '+dup-in-lib' WHERE id=?",
                        (ts, iid))
                self.db.commit()
        return {"scanned": len(rows), "dup": len(dup), "kept": keep,
                "dropped": len(dup) if apply else 0}

    # ==================================================== 短记忆流水（2026-11-27）
    # 目的：跨会话、跨入口（豆包 / workbuddy / DSH / QQ）新开会话时不失忆。
    # 存储：独立表 short_talk，不建向量、不进 FTS、不参与 search，
    #       默认检索由 _where 里的 scope != 'short' 排除掉。
    # 过期：写在行上的 expire_at，清理按行判定，不同来源可用不同 TTL。


    # ---------------------------------------------------------------- 日程簿
    def plan_add(self, *, day: str, item: str, time_text: str = "", place: str = "",
                 talker: str = "owner", source: str = "", note: str = "",
                 status: str = "planned") -> dict[str, Any]:
        """日程簿（2026-11-27）：同一个人、同一天、同一件事再写一次就当更新，不重复堆。"""
        day = str(day or "").strip()[:10]
        item = str(item or "").strip()[:200]
        if not day or not item:
            return {"ok": False, "error": "day-and-item-required"}
        tk = (str(talker or "").strip() or "owner")[:64]
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self.db.lock:
            hit = self.db.execute(
                "SELECT id FROM plan WHERE talker=? AND day=? AND item=? AND status='planned' LIMIT 1",
                (tk, day, item)).fetchone()
            if hit:
                self.db.execute(
                    "UPDATE plan SET time_text=?, place=?, note=?, source=?, updated_at=? WHERE id=?",
                    (str(time_text or "")[:60], str(place or "")[:120], str(note or "")[:500],
                     str(source or "")[:40], now, hit[0]))
                self.db.commit()
                return {"ok": True, "id": hit[0], "updated": True, "day": day, "item": item}
            cur = self.db.execute(
                "INSERT INTO plan (day, time_text, item, place, status, talker, source, note, "
                "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (day, str(time_text or "")[:60], item, str(place or "")[:120],
                 (str(status or "planned")[:20] or "planned"), tk, str(source or "")[:40],
                 str(note or "")[:500], now, now))
            self.db.commit()
            return {"ok": True, "id": cur.lastrowid, "updated": False, "day": day, "item": item}

    def plan_list(self, *, from_day: str | None = None, to_day: str | None = None,
                  talker: str | None = None, all_talkers: bool = False,
                  limit: int = 50, status: str | None = None) -> dict[str, Any]:
        """按日期正序返回日程。默认只看 owner 这一条线，跟短区收口一致。"""
        limit = max(1, min(int(limit or 50), 500))
        if not all_talkers and not (talker and str(talker).strip()):
            talker = "owner"
        clauses: list[str] = []
        params: list[Any] = []
        if from_day:
            clauses.append("day >= ?")
            params.append(str(from_day)[:10])
        if to_day:
            clauses.append("day <= ?")
            params.append(str(to_day)[:10])
        if talker:
            tk = [x.strip() for x in str(talker).split(",") if x.strip()]
            if tk:
                clauses.append("talker IN (%s)" % ",".join("?" * len(tk)))
                params.extend(tk)
        if status:
            clauses.append("status = ?")
            params.append(str(status)[:20])
        sql = ("SELECT id, day, time_text, item, place, status, talker, source, note, "
               "updated_at FROM plan")
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY day ASC, id ASC LIMIT ?"
        rows = self.db.execute(sql, tuple(params) + (limit,)).fetchall()
        items = [{"id": r[0], "day": r[1], "time_text": r[2], "item": r[3], "place": r[4],
                  "status": r[5], "talker": r[6], "source": r[7], "note": r[8],
                  "updated_at": r[9]} for r in rows]
        return {"items": items, "count": len(items)}

    def plan_day(self, *, day: str, talker: str | None = "owner",
                 all_talkers: bool = False, include_inactive: bool = False) -> dict[str, Any]:
        """按单日查本子（2026-11-27 C07，给 persona / 豆包侧读安排用）。

        跟 plan_list 的区别只有两点，都是为了让"照着本子回答"不出错：
        1) 默认只返回 status='planned' 的条目——已经取消/被替换的事不能再被说成"要做"；
           要看全貌时传 include_inactive=true。
        2) 额外返回 changes：当天发生的"取消/替换"，带 note 里留的原值，
           这样对外能说清"这是改过的，不是新加的"（只读，不改任何东西）。
        """
        day = str(day or "")[:10]
        if len(day) != 10:
            return {"ok": False, "error": "bad-day", "hint": "传 YYYY-MM-DD"}
        if not all_talkers and not (talker and str(talker).strip()):
            talker = "owner"
        tk = [x.strip() for x in str(talker).split(",") if x.strip()] if talker else []

        where = ["day = ?"]
        params: list[Any] = [day]
        if tk:
            where.append("talker IN (%s)" % ",".join("?" * len(tk)))
            params.extend(tk)
        base = " AND ".join(where)

        live_sql = ("SELECT id, day, time_text, item, place, status, talker, source, note, "
                    "updated_at FROM plan WHERE " + base)
        live_params = list(params)
        if not include_inactive:
            live_sql += " AND status = 'planned'"
        live_sql += " ORDER BY COALESCE(NULLIF(time_text,''),'zz') ASC, id ASC"
        live = self.db.execute(live_sql, tuple(live_params)).fetchall()

        # 当天被取消/被替换的痕迹：note 里留的是原值，这里原样带出去
        chg_sql = ("SELECT id, day, time_text, item, status, note, updated_at FROM plan WHERE "
                   + base + " AND status IN ('cancelled','replaced') ORDER BY id ASC")
        chg = self.db.execute(chg_sql, tuple(params)).fetchall()

        items = [{"id": r[0], "day": r[1], "time_text": r[2], "item": r[3], "place": r[4],
                  "status": r[5], "talker": r[6], "source": r[7], "note": r[8],
                  "updated_at": r[9]} for r in live]
        changes = [{"id": r[0], "day": r[1], "time_text": r[2], "item": r[3], "status": r[4],
                    "replaced_from": r[5], "updated_at": r[6]} for r in chg]
        return {"ok": True, "day": day, "talker": tk or ["(all)"],
                "items": items, "count": len(items),
                "changes": changes, "changed_count": len(changes),
                "include_inactive": bool(include_inactive)}

    def plan_set(self, *, pid: int, status: str | None = None, day: str | None = None,
                 time_text: str | None = None, item: str | None = None,
                 place: str | None = None, note: str | None = None) -> dict[str, Any]:
        """改一条日程：改期、改时间、改事项、标完成或取消。"""
        sets: list[str] = []
        params: list[Any] = []
        for col, val in (("status", status), ("day", day), ("time_text", time_text),
                         ("item", item), ("place", place), ("note", note)):
            if val is not None:
                sets.append("%s=?" % col)
                params.append(str(val)[:500])
        if not sets:
            return {"ok": False, "error": "nothing-to-update"}
        sets.append("updated_at=?")
        params.append(datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
        with self.db.lock:
            self.db.execute("UPDATE plan SET " + ", ".join(sets) + " WHERE id=?", tuple(params) + (pid,))
            self.db.commit()
        return {"ok": True, "id": pid}



    # ---- 白板按问句检索（2026-11-27 阶段三）
    # 纯文字匹配，零模型成本。治的是「刚说过的事还在 24 小时窗口里，
    # 但排在几百条流水后面，按条数取根本翻不到」——不是检索能力问题，
    # 是"没人拿问句去捞"。
    _Q_STOP = (
        "什么", "怎么", "怎样", "咋样", "咋办", "咋回事", "啥样", "什么样", "为什么",
        "是不是", "有没有", "能不能", "要不要", "行不行", "对不对", "好不好",
        "哪里", "哪个", "哪些", "多少", "几点", "多久", "我们", "你们", "他们",
        "可以", "帮我", "看看", "查查", "一下", "这个", "那个", "这些", "那些",
        "然后", "还有", "现在", "刚才", "今天", "昨天", "前天", "明天", "后天",
        "记得", "说过", "说的", "事情", "东西", "时候", "样子",
    )
    _Q_CHARS = set("的了吗呢吧啊呀哦嗯是在有和就都也还很太更最又再才只不没个这那我你他她它们")




    # 明显的寒暄/应答/枚举式回复，到期直接归档，不进任何队列
    _TRIAGE_JUNK = (
        "你好", "您好", "在吗", "在不在", "测试", "测试一下", "试一下", "哈哈", "呵呵",
        "嗯", "嗯嗯", "好的", "好", "收到", "谢谢", "再见", "晚安", "早", "早上好",
        "ok", "ok的", "继续", "然后呢", "都做", "都同意", "都拍", "按你意思", "按你想",
        "按你说的", "按你建议", "其余按",
    )
    # 转发进来的聊天记录（"面具: 11-27 20:31:01 …"）不是主人自己的话，不当记忆
    _CHATLOG_RE = re.compile(r"\d{2}-\d{2} \d{2}:\d{2}:\d{2}")

    # 2026-11-30：主人下的短指令不能当碎话丢掉。
    # 起因：'旧事召回 也弄 不过另外条会话在调整 等等'、'她只看得到最近 6 条消息 这个不要给限制'
    # 两条都被写进待审池、没人处理、到期 drop —— 主人要的活就这么消失了。
    # 判定口径：用户角色（SQL 已限）、去空白后 6~80 字、不以问号结尾、含祈使动词。
    # 命中就直接落长期库，不进待审池，也不靠人记得去捞。
    _INSTR_VERBS = (
        "弄", "改", "做", "加", "删", "去掉", "停用", "换成", "看看", "看下", "检查",
        "修", "补", "给我", "帮我", "记得", "不要", "别", "开始", "重启", "同步",
        "搬", "接上", "加上", "改成", "处理", "解决", "拆", "装", "换",
        "提高", "降低", "调整", "打开", "关掉", "生成", "整理", "合并", "需要",
        "优化", "改一下", "换一下", "查一下", "看一下", "试一下", "弄一下",
    )
    _INSTR_MIN = 6
    _INSTR_MAX = 80

    # 2026-12-01：疑问句一律不进指令通道。
    # 病灶：原来只挡「以问号结尾」，而 _INSTR_VERBS 里有「需要」「做」「看」这类极宽的词，
    # 于是「需要改动那些客户端？有什么办法」「我们现在是不是QQ直连，中间少一个bridge」
    # 全被判成指令、以 source=short-instruction 直接落进长期库。且这一步排在模型判定之前，
    # 模型连说"这是碎话"的机会都没有。
    # 实测（库内 55 条 short-* 条目）：旧判据命中 42 条(76%)，加三道挡板后 34 条(62%)，
    # 拦下 8 条全部是问句，误伤 0 条。
    # 只挡强疑问信号，不做全文疑问词搜索——当错误方向是"丢活"时，宁可漏拦不可错拦。
    _INSTR_Q_HEAD = re.compile(
        r"^(为什么|为啥|怎么|咋|哪里|哪儿|哪个|谁|什么|多少|几个|"
        r"是不是|有没有|能不能|要不要|可不可以|会不会|行不行|对不对)"
    )
    _INSTR_Q_MID = ("有没有", "是不是", "能不能", "要不要", "可不可以", "会不会", "奇怪")


    _INSTR_BAN_HEAD = re.compile(r"^(不要|别|不准|不许|禁止|千万别|别再)")
    _INSTR_ACT = re.compile(
        r"(装|改成|改|加|删|去掉|搬|换|修|做|打开|关掉|重启|同步|整理|合并|生成|优化|检查)")

    # 2026-12-03：规则路径的问句识别太弱——原来只挡「以问号结尾」，而中文问句大量不带问号
    # （「我老婆在QQ上的权限怎么分配的」「图库现在的增量规则是什么」「MaiBot现在什么情况」）。
    # 那天模型判官又在批量超时，两道都漏，于是待审池 93 条里混进十来条纯问句。
    # 口径：≤40 字才判（长句里的「什么」多半是陈述，如「去看看有啥可以借鉴」），且命中强疑问词。
    # 宁可漏拦：这里只用于"别把问句塞进待审池"，误判代价是丢一句碎话，不是丢活。
    _Q_WORDS = re.compile(
        r"(怎么|为什么|为啥|什么|哪个|哪些|哪里|哪儿|是否|能不能|可不可以|"
        r"多少|几个|几点|咋|啥|谁|啥时候|吗$|呢$)"
    )


    # 2026-11-28：short_talk 原来没有"判过没"的标记，同一条在"还剩 6 小时→真正过期"
    # 这段窗口里会被分诊重复判十几遍。加 triage_at 列，判过就跳过。
    # 表是早期裸 SQL 建的、库里没有正经迁移机制，所以在这里自愈：缺列就补，补完记标志。
    _triage_col_ready = False










    def close(self) -> None:
        self.db.close()





