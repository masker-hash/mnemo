"""短记忆（short_talk）一族：分诊/写入/检索/清理/读取/时间窗。

S2（T-429 P2-3）：从 store.py 的 MemoryStore 迁出，改用 mixin 方式挂回主类
（class MemoryStore(ShortMixin)）。方法体一字未改（保持原有 4 空格缩进），
只是换了宿主类——短记忆用独立表 short_talk，边界清楚。
"""
from __future__ import annotations

# 2026-12-11（R2）：显式声明最常用的 stdlib 名（原靠 storekit 的 star import 带进来）
import json  # noqa: F401
from typing import Any  # noqa: F401

from .storekit import *  # noqa: F401,F403  与 store.py 共用同一套导入/常量/工具函数


class ShortMixin:
    def short_add(self, items: list[dict[str, Any]], *, timeout_hours: float | None = None,
                  dedupe_full: bool = False) -> dict[str, Any]:
        """批量写流水。items 每项：{content, role?, client?, session_id?, seg?, ts?, meta?}

        2026-11-29 第二次调整：保留期 72 小时 → 一年（8760）。主人当场拍板"拉长"。
        现状（2026-12-13 核对）：主人原话与摘要 4380 小时（半年）、助手回复 360 小时（15 天），
        一年只在 11-29 到收到半年之间短暂生效；常量见 storekit.SHORT_TTL_HOURS。
        算过账：当前 573 条 / 5.4 万字，按这个量一年约 18 MB，半年约 9 MB，对 NAS 完全无压力。
        意义不在省空间，在于——长期库只能答"我提炼过的事"，白板是唯一还留着
        "他到底怎么说的"的地方。72 小时一过，那句话就永远消失（长期库只有改写稿）。
        Memory Tax 那篇论文唯一有效的补丁就是"原始历史也检索一遍"，前提是原始历史得还在。
        """
        if not items:
            return {"written": 0, "cap_evicted": 0, "cap_archived": 0, "note": "empty"}
        # 2026-11-30：保留期加下限。原来调用方传多少就按多少，persona 传 24、豆包传 72，
        # 服务端设计的一年根本落不了地（实测 1043 条里 413 条只活三天）。
        # 现在不管传多短，最少按 SHORT_TTL_HOURS（半年）算；要更长才需要显式传。
        ttl = max(float(SHORT_TTL_HOURS), float(timeout_hours or 0), 0.0005)
        # 2026-11-30 分角色保留期：助手回复按 SHORT_TTL_HOURS_ASSISTANT（15 天）算，
        # 主人说的话和 digest 摘要仍按半年。见常量处的说明。
        ttl_asst = min(ttl, float(SHORT_TTL_HOURS_ASSISTANT))
        now = datetime.now(timezone.utc)
        now_s = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        expire = (now + timedelta(hours=ttl)).strftime("%Y-%m-%dT%H:%M:%SZ")
        expire_asst = (now + timedelta(hours=ttl_asst)).strftime("%Y-%m-%dT%H:%M:%SZ")
        rows: list[tuple[Any, ...]] = []
        # 2026-11-27（记忆分层阶段一）：白板补凭据脱敏。
        # 长期库 remember() 早就内置了，白板入口一直漏着；一旦原话归档留 90 天，
        # 这个缺口就从"漏一天"变成"漏三个月"，必须先堵。
        # 用同一个 redact_credentials 和同一个开关 redact.mode，两边行为一致。
        redact_on = str(self.db.policy().get("redact.mode") or "on") != "off"
        redacted = 0
        for it in items:
            content = str(it.get("content") or "").strip()
            if not content:
                continue
            if redact_on:
                content, _kinds = redact_credentials(content)
                if _kinds:
                    redacted += 1
            _role = str(it.get("role") or "user")[:20]
            rows.append((
                str(it.get("ts") or "").strip() or now_s,
                str(it.get("client") or "")[:40],
                _role,
                content[:4000],
                str(it.get("session_id") or "")[:80],
                str(it.get("seg") or "")[:40],
                expire_asst if _role == "assistant" else expire,
                json.dumps(it.get("meta") or {}, ensure_ascii=False)[:2000],
                # 2026-12-14 修：写入侧把空 talker 归一成 "owner"，与 short_recent /
                # short_probe / short_search 三处「空就按 owner 查」对齐。原来写空、查 owner
                # 的行永远匹配不上，表现为「刚写进去的话自己搜不到」。
                (str(it.get("talker") or "").strip() or "owner")[:64],
                # 2026-11-30：调用方可以直接报项目（比如豆包侧知道自己在哪个项目里），
                # 没报才退回按 session_id 查映射表。这样新入口不用先登记映射就能归对项目。
                str(it.get("proj") or "")[:40],
            ))
        if not rows:
            return {"written": 0, "cap_evicted": 0, "cap_archived": 0, "note": "all-empty"}
        # 写入幂等（c4-short-dedupe-20261127，2026-11-28 改窗）：白板是多入口共写的，同一句话常被
        # 采集器和模型各写一遍，或 QQ / 电脑端 / 豆包各写一遍；谁先写谁算，后来的记 dup 跳过，
        # 免得重复条目把窗口和上下文都占满。
        # 2026-11-28：原窗 10 分钟 < 采集器 15 分钟一轮，同一句会被反复采进来。窗改为覆盖
        # 整段白板生命期（默认 = ttl），由 policy sim.short_dedup_minutes 覆盖；键仍是精确匹配，
        # 白板存原话，模糊匹配会误杀「1、2、3 都做」这类短句。
        dedup_minutes = int(self.db.policy().get("sim.short_dedup_minutes") or 0) or int(ttl * 60)
        # 2026-12-05 W3：dedupe_full 用于回灌/补投。去重条件按条目 ts 比 since，
        # 带原 ts 补一周前的话时 10 分钟窗一条也覆盖不到（实测 3237 条补投落库 318 条，316 条是重复）。
        since = ("1970-01-01T00:00:00Z" if dedupe_full
                 else (now - timedelta(minutes=dedup_minutes)).strftime("%Y-%m-%dT%H:%M:%SZ"))
        written, dup = 0, 0
        # 第31层：这次写了哪些会话，提交后挂进抽取队列（同一会话只挂一次）
        _enq_sids: list[str] = []
        # 第32层补丁（2026-12-12 傍晚）：只有主人自己的话才入队。
        # 病灶：qq-group 的群聊被入队后抽出 32 条候选、2 条当场进库，
        # 内容是别人（对方/某人）在群里说的话——跨链泄露，必须按 talker 收口。
        # 关掉这个开关（extract.queue_owner_only=0）会退回"凡是白板都抽"的旧行为。
        try:
            _enq_owner_only = float(self.db.policy().get("extract.queue_owner_only", 1) or 0) > 0
        except Exception:
            _enq_owner_only = True

        def _ts_dt(s: str):
            for _f in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%d %H:%M:%S"):
                try:
                    return datetime.strptime(s, _f).replace(tzinfo=timezone.utc)
                except Exception:
                    pass
            return None

        with self.db.lock:
            for row in rows:
                _ts, _cli, _role, _content, _sid, _seg, _exp, _meta, _tk, _pj = row
                # 2026-12-07（T-335 续）：去重窗从「这条自己的 ts」往前推，不再从 now 往前推。
                # 病灶：sim.short_dedup_minutes 配的是 10 分钟。补投一周前的话时 now 在 12-07，
                # 窗只盖到 12-07 05:16，而条目 ts 是 12-02 —— 窗永远够不着自己，
                # 于是同一句补投几次就写几条。实测 12-02 那条「单子来了，还是自首单」
                # 被写了 226 次，全表 16,596 条里 12,819 条是这种重复。
                # 改成按条目 ts 算窗：只要这句话自己那个时刻前后 10 分钟已有同内容，就是重复。
                _tsd = _ts_dt(_ts) or now
                since_i = ("1970-01-01T00:00:00Z" if dedupe_full else
                           (_tsd - timedelta(minutes=dedup_minutes)).strftime("%Y-%m-%dT%H:%M:%SZ"))
                hit = self.db.execute(
                    "SELECT id FROM short_talk WHERE talker=? AND role=? AND content=? "
                    "AND ts>=? AND (expire_at IS NULL OR expire_at>?) LIMIT 1",
                    (_tk, _role, _content, since_i, now_s),
                ).fetchone()
                if hit:
                    dup += 1
                    continue
                # 2026-11-30 三级分层：写入时按 session_id 从 short_proj_map 取项目；
                # 新会话还没归项目时留 NULL，读取侧自动降级到「端」这一级。
                self.db.execute(
                    "INSERT INTO short_talk "
                    "(ts, client, role, content, session_id, seg, expire_at, meta, talker, proj) "
                    "VALUES (?,?,?,?,?,?,?,?,?,"
                    "COALESCE(NULLIF(?, ''), "
                    "(SELECT proj FROM short_proj_map WHERE session_id = ?)))",
                    (*row, row[4]),
                )
                written += 1
                if _sid and (_tk == "owner" or not _enq_owner_only) and _sid not in _enq_sids:
                    _enq_sids.append(_sid)
            self.db.commit()
            # 第31层（2026-12-12）：白板写入即入队。这里只做一次毫秒级 upsert，
            # 不调模型、不阻塞本次请求；真正的抽取交给 queue_worker 线程，
            # 等这个会话静默 45 秒后再按水位抽增量。
            # 开关 policy.extract.queue_on_write（默认 1，设 0 退回纯夜跑）。
            try:
                if _enq_sids and float(self.db.policy().get("extract.queue_on_write", 1) or 0) > 0:
                    from .extract_v2 import enqueue_extract as _enq
                    _enq(self.db, _enq_sids, client=str(rows[0][1] or "") if rows else "")
            except Exception as _exc:
                log.warning("queue enqueue failed: %s", _exc)
            # ---- 容量护栏（2026-11-29）：白板不能装满，最大95%（主人原话「白板不能装满，最大95%」2026-11-29）----
            # 写入提交后在同一把锁里滚出最老的溢出条目：先搬进 short_archive 再删（列清单与
            # short_purge 完全一致），搬失败回滚本轮滚出、白板保持超出——宁多留，不丢话。
            cap_evicted, cap_archived = 0, 0
            try:
                try:
                    _pol = self.db.policy()
                except Exception:
                    _pol = {}
                try:
                    _cap_n = int(_pol.get("short.capacity") or 2000)
                except (TypeError, ValueError):
                    _cap_n = 2000
                try:
                    _cap_pct = int(_pol.get("short.cap_pct") or 95)
                except (TypeError, ValueError):
                    _cap_pct = 95
                _cap = max(0, _cap_n * _cap_pct // 100)
                _cnt = int(self.db.q1("SELECT count(*) AS n FROM short_talk")["n"])
                if _cap and _cnt > _cap:
                    _overflow = _cnt - _cap
                    # 2026-11-30：滚出顺序改成"先助手、后主人"。助手回复本来就只留 15 天，
                    # 主人原话要留半年——不能因为助手话多（占字数 86%）就把主人原话一起挤掉。
                    _old_ids = [int(r["id"]) for r in self.db.q(
                        "SELECT id FROM short_talk "
                        "ORDER BY CASE WHEN role='assistant' THEN 0 ELSE 1 END, ts ASC, id ASC "
                        "LIMIT ?",
                        (_overflow,))]
                    if _old_ids:
                        _now = now.strftime("%Y-%m-%dT%H:%M:%SZ")
                        _marks = ",".join("?" * len(_old_ids))
                        try:
                            _cur = self.db.execute(
                                "INSERT OR IGNORE INTO short_archive "
                                "(ts, client, role, content, session_id, seg, expire_at, meta, talker, archived_at, proj) "
                                "SELECT ts, client, role, content, session_id, seg, expire_at, meta, talker, ?, proj "
                                "FROM short_talk WHERE id IN (%s)" % _marks,
                                [_now, *_old_ids],
                            )
                            cap_archived = int(_cur.rowcount or 0)
                            self.db.execute("DELETE FROM short_talk WHERE id IN (%s)" % _marks, _old_ids)
                            self.db.commit()
                            cap_evicted = len(_old_ids)
                            self.db.oplog("short_cap_evict", "short_talk", {
                                "overflow": _overflow, "evicted": cap_evicted,
                                "archived": cap_archived, "cap": _cap,
                                "capacity": _cap_n, "cap_pct": _cap_pct, "count": _cnt,
                            }, actor="short-add")
                        except Exception as exc:  # 搬失败：回滚本轮滚出，白板保持超出，宁多留不丢话
                            try:
                                self.db.rollback()
                            except Exception:
                                pass
                            cap_evicted, cap_archived = 0, 0
                            log.warning("short_add cap-evict failed, kept %s rows: %s",
                                        _overflow, exc)
            except Exception as exc:  # 护栏本身出错也不能影响写入主流程
                log.warning("short_add cap guard skipped: %s", exc)
        return {"written": written, "dup": dup, "redacted": redacted,
                "expire_at": expire, "ttl_hours": ttl,
                "cap_evicted": cap_evicted, "cap_archived": cap_archived}

    def short_read(
        self,
        *,
        limit: int = 200,
        since_hours: float | None = None,
        client: str | None = None,
        only_src: str | None = None,
        skip_src: str | None = None,
        talker: str | None = None,
        include_expired: bool = False,
        all_talkers: bool = False,
        role: str | None = None,
        before_id: int | None = None,
        before_ts: str | None = None,
    ) -> dict[str, Any]:
        """读流水，按时间正序返回（读起来像聊天记录）。默认只给未过期的。

        2026-11-27：默认收口到 owner 这条线。别人的对话不因为"没传对象"就露出来；
        真要全看（导出、体检、排查）显式传 all_talkers=True。

        2026-11-27 补（跨端不漏）：加 role 过滤和 before_id 翻页。
        原来只有"取最新 N 条"一种口径，N 一满就漏掉更早的；调用方想取全也没法翻页。
        before_id 传上一页最老那条 id，取比它更早的一页，正好首尾相接不重不漏。
        """
        limit = max(1, min(int(limit or 200), 2000))
        if not all_talkers and not (talker and str(talker).strip()):
            talker = "owner"
        now = datetime.now(timezone.utc)
        clauses: list[str] = []
        params: list[Any] = []
        if not include_expired:
            clauses.append("expire_at > ?")
            params.append(now.strftime("%Y-%m-%dT%H:%M:%SZ"))
        if since_hours:
            cutoff = (now - timedelta(hours=float(since_hours))).strftime("%Y-%m-%dT%H:%M:%SZ")
            clauses.append("ts >= ?")
            params.append(cutoff)
        _cl, _cp = _src_clause(client, only_src, skip_src)
        if _cl:
            clauses.append(_cl)
            params.extend(_cp)
        if role:
            _r = [x.strip() for x in str(role).split(",") if x.strip()]
            if _r:
                clauses.append("role IN (" + ",".join("?" * len(_r)) + ")")
                params.extend(_r)
        if before_id:
            # 翻页游标必须和排序键同口径：排序是 ts DESC, id DESC，
            # 所以游标也得是 (ts, id) 复合；只拿 id 比会在"ts 与 id 不同序"的
            # 数据上错位（补录的老对话、导入的历史数据都会踩这个）。
            if before_ts:
                clauses.append("(ts < ? OR (ts = ? AND id < ?))")
                params.extend([str(before_ts)[:32], str(before_ts)[:32], int(before_id)])
            else:
                clauses.append("id < ?")
                params.append(int(before_id))
        if talker:
            # 支持一次要几个对象：talker 传 "1234567,owner" 这样逗号分隔
            who = [t.strip() for t in str(talker).split(",") if t.strip()]
            if who:
                clauses.append("talker IN (" + ",".join("?" * len(who)) + ")")
                params.extend(who)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        total = self.db.q1("SELECT count(*) AS n FROM short_talk" + where, tuple(params))["n"]
        rows = self.db.q(
            "SELECT id, ts, client, role, content, session_id, seg, expire_at, talker, proj "
            "FROM short_talk"
            + where + " ORDER BY ts DESC, id DESC LIMIT ?",
            params + [limit],
        )
        items = _mark_src([dict(r) for r in rows])
        items.reverse()
        return {"count": len(items), "total": total, "truncated": total > len(items),
                "oldest_id": items[0]["id"] if items else None,
                "oldest_ts": items[0]["ts"] if items else None,
                "items": items}

    def short_window(
        self,
        *,
        hours: float = 72.0,
        role: str | None = None,
        client: str | None = None,
        only_src: str | None = None,
        skip_src: str | None = None,
        talker: str | None = None,
        all_talkers: bool = False,
        max_items: int = 5000,
        after_id: int | None = None,
    ) -> dict[str, Any]:
        """取「整段窗口」内的全部流水，一条不漏（2026-11-27 跨端不漏）。

        和 short_read 的区别：short_read 是"取最新 N 条"，N 一满就漏早的；
        这里是"这个时间窗里有多少给多少"，返回 total / truncated / 时间跨度，
        调用方一眼能看出有没有漏，不用自己算。

        口径：未过期（expire_at > now）且 ts 在窗口内。已过期的部分请走归档接口。
        代价：24 小时 2000 条上下、内网几十毫秒，比反复翻页省事得多。

        2026-11-29：默认窗口 24 → 72 小时，与 short_add 的保留期对齐。
        """
        now = datetime.now(timezone.utc)
        now_s = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        hours = max(0.05, float(hours or 72.0))
        cutoff = (now - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
        max_items = max(1, min(int(max_items or 5000), 20000))
        if not all_talkers and not (talker and str(talker).strip()):
            talker = "owner"
        clauses: list[str] = ["expire_at > ?", "ts >= ?"]
        params: list[Any] = [now_s, cutoff]
        # 2026-12-05 W3：增量游标。客户端带 after_id=上次的 last_id，
        # 只取 id 更大的新增；此时按 id 升序翻页（ts 会被回灌/补录打乱，不能当游标）。
        if after_id is not None:
            clauses.append("id > ?")
            params.append(int(after_id))
        _cl, _cp = _src_clause(client, only_src, skip_src)
        if _cl:
            clauses.append(_cl)
            params.extend(_cp)
        if role:
            _r = [x.strip() for x in str(role).split(",") if x.strip()]
            if _r:
                clauses.append("role IN (" + ",".join("?" * len(_r)) + ")")
                params.extend(_r)
        if talker:
            who = [t.strip() for t in str(talker).split(",") if t.strip()]
            if who:
                clauses.append("talker IN (" + ",".join("?" * len(who)) + ")")
                params.extend(who)
        where = " WHERE " + " AND ".join(clauses)
        total = self.db.q1("SELECT count(*) AS n FROM short_talk" + where, tuple(params))["n"]
        rows = self.db.q(
            "SELECT id, ts, client, role, content, session_id, seg, expire_at, talker, proj "
            "FROM short_talk" + where + " ORDER BY "
            + ("id ASC" if after_id is not None else "ts ASC, id ASC") + " LIMIT ?",
            tuple(params) + (max_items,),
        )
        items = _mark_src([dict(r) for r in rows])
        return {
            "count": len(items),
            "total": total,
            "truncated": total > len(items),
            "window_hours": hours,
            "cutoff": cutoff,
            "oldest_ts": items[0]["ts"] if items else None,
            "newest_ts": items[-1]["ts"] if items else None,
            "last_id": (max(i["id"] for i in items) if items else None),
            "max_id": self.db.q1("SELECT max(id) AS m FROM short_talk")["m"],
            "items": items,
        }

    def short_search(
        self,
        q: str,
        *,
        hours: float = 72.0,
        limit: int = 20,
        client: str | None = None,
        talker: str | None = None,
        all_talkers: bool = False,
        role: str | None = None,
        include_archive: bool = False,
    ) -> dict[str, Any]:
        """按问句在流水里捞原话，返回带分数的条目和命中词（便于排查为什么捞到/没捞到）。

        include_archive=True 时改搜归档表（问「前天说过什么」用）。
        2026-11-29：默认窗口 24 → 72 小时，与白板保留期对齐。
        """
        terms = self._query_terms(q)
        whole = re.sub(r"\s+", "", str(q or ""))
        if not terms:
            return {"query": q, "terms": [], "count": 0, "total": 0, "items": [],
                    "note": "问句里没有可检索的实词"}
        now = datetime.now(timezone.utc)
        now_s = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        hours = max(0.05, float(hours or 72.0))
        cutoff = (now - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
        limit = max(1, min(int(limit or 20), 200))
        if not all_talkers and not (talker and str(talker).strip()):
            talker = "owner"

        clauses: list[str] = ["ts >= ?"]
        params: list[Any] = [cutoff]
        if not include_archive:
            clauses.insert(0, "expire_at > ?")
            params.insert(0, now_s)
        if client:
            clauses.append("client = ?")
            params.append(str(client)[:40])
        if role:
            _r = [x.strip() for x in str(role).split(",") if x.strip()]
            if _r:
                clauses.append("role IN (" + ",".join("?" * len(_r)) + ")")
                params.extend(_r)
        if talker:
            who = [t.strip() for t in str(talker).split(",") if t.strip()]
            if who:
                clauses.append("talker IN (" + ",".join("?" * len(who)) + ")")
                params.extend(who)
        table = "short_archive" if include_archive else "short_talk"
        where = " WHERE " + " AND ".join(clauses)
        # 2026-12-14 性能修：原来把窗口内最多 8000 条全量拉回 Python，再逐条做
        # 正则归一化、逐词 df 统计、逐条打分。实测单次白板检索 483 毫秒，
        # 同一个 memory_recall 里它一个人吃掉 96%。改成两步：
        #   1) 用 SQLite 的 LIKE（C 层）逐个词算 df，再只把"至少含一个词"的行拉回来；
        #   2) 一行都不含的行原本 score 必然是 0、会被 continue 丢掉，所以结果集不变。
        def _like(term: str) -> str:
            esc = (str(term).replace("\\", "\\\\")
                   .replace("%", "\\%").replace("_", "\\_"))
            return "%" + esc + "%"

        # 2026-12-14 第二刀：加了中文两字倒排表 short_gram 之后，
        # 两字词不再走 "content LIKE '%词%'" 全表扫，改走 (gram, sid) 主键索引。
        # 实测同一个问句：候选集 LIKE 143.8ms → gram 23.2ms，行数 1074 = 1074 完全一致
        # （两字词与子串匹配严格等价，不是近似）。df 也从 84.8ms 降到 0.05~2.3ms/词。
        # 超过两字的词切成两字切片求交，是"含全部切片"的超集，召回只多不漏，
        # 由后面的 _match_score 精确打分收口。含空白的词与归档表仍退回 LIKE。
        def _gram_parts(term: str) -> list[str]:
            s_ = str(term or "")
            if len(s_) < 2 or any(ch.isspace() for ch in s_):
                return []
            return [s_[i:i + 2] for i in range(len(s_) - 1)]

        # 2026-12-14 修：上面那刀要用的 short_gram 表，建表迁移还没落地（全仓搜不到
        # CREATE TABLE short_gram）。表不在时原来每条 term 都抛 no such table，被下面
        # 的 `except Exception: df[_t] = 0` 吞成 0 —— df 全 0 就让 _probe 空、_any 变成
        # "1=0"、候选集恒空，最后返回「问句里的实词在本次范围内一条都没出现过」。
        # 实测：白板写了 4 条，问「空调温度」「路由器」「体检」全是 count=0 scanned=0。
        # 慢总比错好，所以先探测，缺表就整段退回 content LIKE（正确性优先，慢 140 毫秒）。
        _has_gram = False
        if table == "short_talk":
            try:
                _has_gram = int(self.db.q1(
                    "SELECT COUNT(*) AS n FROM sqlite_master "
                    "WHERE type='table' AND name='short_gram'")["n"] or 0) > 0
            except Exception:                 # noqa: BLE001
                _has_gram = False

        def _cond(term: str) -> tuple[str, tuple]:
            gs = _gram_parts(term) if (table == "short_talk" and _has_gram) else []
            if not gs:
                return "content LIKE ? ESCAPE '\\'", (_like(term),)
            head = "id IN (SELECT sid FROM short_gram WHERE gram = ?"
            tail = "".join(" AND sid IN (SELECT sid FROM short_gram WHERE gram = ?)"
                           for _ in gs[1:])
            return head + tail + ")", tuple(gs)

        df: dict[str, int] = {}
        for _t in terms:
            _sql, _ps = _cond(_t)
            try:
                df[_t] = int(self.db.q1(
                    "SELECT COUNT(*) AS n FROM " + table + where
                    + " AND (" + _sql + ")", tuple(params) + _ps)["n"] or 0)
            except Exception:                      # noqa: BLE001
                df[_t] = 0
        # 圈候选只用最稀有的几个词：碎片词（「忆库」「库端」）命中上千行，拉回来也是废的
        # 圈候选仍用"全部词 OR"，与改造前完全同口径 —— 试过只拿 df ≤ 200 的稀有词，
        # 单次能再快一倍，但「回收闸是怎么工作的」这类问句的打分总量从 225 掉到 15，
        # 白板捞旧话的召回会被砍，那不是优化是改行为，不做。
        _probe = sorted([t for t in terms if df.get(t, 0) > 0], key=lambda t: df[t])[:6]
        _conds = [_cond(t) for t in _probe]
        _any = " OR ".join("(" + c_ + ")" for c_, _ in _conds) or "1=0"
        cand = self.db.q(
            "SELECT id, ts, client, role, content, session_id, seg, talker FROM " + table
            + where + " AND (" + _any + ") ORDER BY ts DESC, id DESC LIMIT 8000",
            tuple(params) + tuple(p_ for _, ps_ in _conds for p_ in ps_))
        texts = [re.sub(r"\s+", "", str(r["content"] or "")).lower() for r in cand]
        n_doc = max(1, len(texts))
        kept = [t for t in terms if df.get(t, 0) > 0]
        dropped = [t for t in terms if df.get(t, 0) == 0]
        if not kept:
            return {"query": q, "terms": terms, "scanned": len(cand),
                    "count": 0, "total": 0, "items": [], "hours": hours,
                    "include_archive": include_archive,
                    "note": "问句里的实词在本次范围内一条都没出现过（可能已过期归档，或根本没聊过）"}
        # 越稀有越重：只出现在 1 条里的词，权重远高于出现 20 多条的泛词
        weights = {t: max(0.05, math.log((n_doc + 1.0) / (df[t] + 0.5))) for t in kept}
        terms = kept

        scored = []
        for r, c in zip(cand, texts):
            sc, hit = self._match_score(c, terms, whole, weights, normalized=True)
            if sc <= 0:
                continue
            try:
                # 2026-12-14：strptime 每调用一次都会去读一次 locale（_strptime 内部
                # getlocale），1067 行就是 72 毫秒，占了整条检索三分之一的墙钟。
                # fromisoformat 是 C 实现，同规模 1 毫秒级，格式本来就一致。
                _ts = str(r["ts"]).replace("Z", "+00:00")
                _dt = datetime.fromisoformat(_ts)
                if _dt.tzinfo is None:
                    _dt = _dt.replace(tzinfo=timezone.utc)
                age_h = (now - _dt).total_seconds() / 3600.0
            except Exception:               # noqa: BLE001
                age_h = hours
            fresh = max(0.0, 1.0 - age_h / max(hours, 0.1)) * 2.0
            row = dict(r)
            row["score"] = round(sc + fresh, 2)
            row["hit"] = hit
            scored.append(row)
        scored.sort(key=lambda x: (-x["score"], x["ts"]))
        return {"query": q, "terms": terms, "dropped": dropped, "scanned": len(cand),
                "hours": hours, "include_archive": include_archive,
                "count": min(limit, len(scored)), "total": len(scored),
                "items": scored[:limit]}

    def short_triage(self, *, apply: bool = False, lead_hours: float = 6.0,
                     limit: int = 40, sim_dup: float | None = None,
                     min_chars: int = 12, actor: str = "scheduler",
                     ids: list[int] | None = None,
                     min_age_hours: float = 48.0) -> dict[str, Any]:
        """白板到期前的分诊：先判该留还是该放，留下的进待审队列，不直接写长期库。

        为什么加（2026-11-28 主人提出）：原来 short_purge 只看 expire_at，到 72 小时整条
        搬进 short_archive，重要的话就在归档表里躺 90 天没人看，等于丢了。
        主人原话：「白板装满老的不能直接丢，应该加个判断该入库还是丢」。

        为什么先进 inbox 而不是直接写长期库（2026-11-28 19:40 试出来的）：
        第一版直接调 remember 写长期库，一轮就灌进 38 条，其中七成是
        「1、2、3、5、6 都做」「AutoClaw 没有记忆」这类过程性对话——原话进主库会稀释向量、
        把检索冲乱。纯词法打分也判不准（用这 38 条实测：正例只中 2/6、反例误留 4/24）。
        所以改成：规则只挡明确垃圾，剩下的一律进 inbox 待审，由 gate/promote 流程决定归属。
        「判断」这个动作留下来了，主库却不会被污染。

        判据：
          1. 只看主人说的话（role=user），长度 ≥ min_chars；
          2. 问句、聊天记录转发（含 HH:MM:SS）、纯应答/枚举 → 直接归档，不进队列；
          3. 拿这句去长期库语义检索，最高相似度 ≥ sim_dup 视为"已经记过了"，跳过；
          4. 剩下的写 inbox(status=pending)，meta 里留 short_id 和原时间，能追回原话。
          5. 判过的在 short_talk.triage_at 上打时间戳，下一轮不再重复判。

        2026-11-29：sim_dup 改走 policy（sim.triage_dup），查不到回落 0.82。

        2026-11-30：选行窗口与保留期脱钩。原来按 `expire_at <= now+lead_hours` 挑，
        TTL 一改长，沉淀节奏就跟着一起被拖（半年 → 182 天后才判）。现在按
        `ts <= now - min_age_hours`（默认 48 小时）判，保留期改多长都不影响；
        `expire_at` 只留作短 TTL 行的兜底。

        2026-11-29（「待审池模型定」）：ids 显式给了就忽略到期窗口、按 id IN(...) AND triage_at IS NULL
        选行（仍限 role=user、min_chars），供采集器每轮把扫过的 short_id 送来「按轮提炼」（上限 200）。
        规则挡垃圾 + 语义查重之后、写 inbox 之前加模型判定：每批 ≤20 条一次 LLM 调用
        （MNEMO_LLM_*，timeout 4s），keep → 写 inbox(gate_stage='model', gate_score=0.8,
        gate_reason='模型判定:'+reason)，drop → 不进池、计 model_dropped；模型没配置/失败/超时
        → 整体回落原规则路径（gate_stage='rule'），绝不卡流程。out 加 model_kept/model_dropped。
        """
        if sim_dup is None:
            try:
                sim_dup = float(self.db.policy().get("sim.triage_dup") or 0.82)
            except (TypeError, ValueError):
                sim_dup = 0.82
        horizon = (datetime.now(timezone.utc)
                   + timedelta(hours=float(lead_hours))).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._ensure_triage_col()
        # ids 模式（2026-11-29「按轮提炼」）：显式给了 id 就忽略到期窗口，按 id 选行；
        # 去重后上限 200，与采集器单轮 seen_ids 上限一致，防 API 大包拖死判官。
        uniq_ids: list[int] = []
        if ids:
            for _i in ids:
                try:
                    _v = int(_i)
                except (TypeError, ValueError):
                    continue
                if _v > 0 and _v not in uniq_ids:
                    uniq_ids.append(_v)
        uniq_ids = uniq_ids[:200]
        ids_mode = bool(uniq_ids)
        if ids_mode:
            _marks = ",".join("?" * len(uniq_ids))
            rows = self.db.q(
                "SELECT id, ts, client, role, content, talker FROM short_talk "
                "WHERE id IN (%s) AND role = 'user' AND length(content) >= ? "
                "AND triage_at IS NULL "
                "ORDER BY ts ASC" % _marks,
                [*uniq_ids, int(min_chars)],
            )
        else:
            # 2026-11-30：窗口从「快过期才判」改成「写入满 min_age_hours 就判」。
            # 原来用 expire_at <= now+6h 选行，是绑在 TTL 上的：TTL=72h 时等于写入后 66 小时判。
            # 保留期改半年（4380h）后，同一条老逻辑会把知识沉淀推到 182 天后 —— 白板半年内
            # 一直堆着没提炼过的原话，等于把 «3 天沉淀» 悄悄变成 «半年后再说»。
            # 现在按写入时间判，跟 TTL 脱钩；同时保留 expire_at 兜底，
            # 防止哪天有短 TTL 的行还没到 48 小时就到期、来不及判。
            age_cutoff = (datetime.now(timezone.utc)
                          - timedelta(hours=float(min_age_hours))).strftime("%Y-%m-%dT%H:%M:%SZ")
            # 2026-12-01：SQL 不再用 length(content)>=min_chars 预滤。
            # 病灶：这里先滤一道，下面 `if n < min_chars: why="too-short"` 就成了死代码——
            # 短消息一条都进不来，也就永远拿不到 triage_at 标记。实测库里 371 条「待判」，
            # 293 条是「你做」「自己推进」这类 <12 字的碎句，它们既不判也不标，
            # 一直挂到半年后 expire_at 才走。真正该判的只有 78 条。
            # 现在一律放进候选，由规则判 too-short 当场打戳。
            # 2026-12-07（T-334 续）：只判主人说的话。
            # 病灶：分诊原来不区分谁说的。实测未分诊 2,606 条里 2,464 条（95%）是
            # 群里别人聊的 —— 那些对「她记住主人」毫无用处，却把算力全占了，
            # 主人自己那 142 条排在后面等着，等成了「她记不住最近的事」。
            # 判据：talker='owner' 是主人（实测 8,376 条都这么标），群友存的是真 QQ 号；
            # 非 qq 渠道（doubao / dsh / workbuddy）默认都算主人说的。
            # 名单可用 MNEMO_OWNER_TALKERS 覆盖（逗号分隔），标记方式变了不用改代码。
            _owners = [o.strip().lower() for o in
                       (os.getenv("MNEMO_OWNER_TALKERS") or "owner").split(",") if o.strip()]
            _oph = ",".join("?" * len(_owners))
            rows = self.db.q(
                "SELECT id, ts, client, role, content, talker FROM short_talk "
                "WHERE (ts <= ? OR expire_at <= ?) AND role = 'user' "
                "AND triage_at IS NULL "
                "AND (client IS NULL OR lower(coalesce(client,'')) != 'qq' "
                "     OR lower(coalesce(talker,'')) IN (%s)) "
                "ORDER BY ts ASC LIMIT ?" % _oph,
                (age_cutoff, horizon, *_owners, max(1, int(limit)) * 4),
            )

        dropped: list[dict[str, Any]] = []
        candidates: list[dict[str, Any]] = []
        for r in rows:
            body = " ".join(str(r["content"] or "").split()).strip()
            n = len(body)
            why = ""
            if n < int(min_chars):
                why = "too-short"
            elif self._looks_like_question(body):
                why = "question"
            elif self._CHATLOG_RE.search(body):
                why = "chatlog"
            elif body in self._TRIAGE_JUNK or any(body.startswith(j) for j in self._TRIAGE_JUNK):
                why = "junk"
            if why:
                dropped.append({"id": int(r["id"]), "why": why})
                continue
            candidates.append({"id": int(r["id"]), "ts": r["ts"], "client": r["client"],
                               "talker": r["talker"], "content": body})
            # ids 模式不设候选上限：送来多少判多少（store 侧已封顶 200）。
            if not ids_mode and len(candidates) >= max(1, int(limit)) * 2:
                break

        kept: list[dict[str, Any]] = []
        dups: list[dict[str, Any]] = []
        sims: dict[int, float] = {}
        for item in candidates:
            # ids 模式不截 kept；窗口模式 kept 封顶 limit（原来按 written 计，写失败才会超出）。
            if not ids_mode and len(kept) >= max(1, int(limit)):
                break
            # 2026-12-07（T-334）：查重不再整套检索。
            # 病灶：这里原来调的是完整 search()——四通道 RRF + 图扩散 + 权限过滤全跑一遍，
            # 实测 3.6 秒/条（干跑 40 条用了 142.7 秒）。而每天新话 2,278 条、每轮上限 40 条，
            # 一天只能判 1,920 条 —— 常年欠账，12-02 的话到今天还压在白板里没判。
            # 查重其实只要一个"最像的有多像"：先问向量索引拿余弦，低于粗筛线就直接过；
            # 只有真像（≥0.70）才回头走完整 search 复核，保证 sim 口径跟阈值一致。
            sim, dup_title = 0.0, ""
            _quick, _qt = self._quick_dup_sim(item["content"])
            if _quick < 0.70:
                sim, dup_title = _quick, _qt
            else:
                try:
                    hit = self.search(item["content"], k=1, touch=False, explain=False)
                    top = (hit.get("results") or [{}])[0] if hit.get("results") else {}
                    sim = float(top.get("sim") or 0.0)
                    dup_title = str(top.get("title") or "")[:40]
                except Exception:
                    log.exception("triage search failed for short %s", item["id"])
                    sim, dup_title = _quick, _qt
            sims[item["id"]] = sim
            if sim >= float(sim_dup):
                dups.append({"id": item["id"], "sim": round(sim, 3), "near": dup_title})
                continue
            kept.append(item)

        # ---- 模型判定（2026-11-29「待审池模型定」）：规则挡垃圾 + 语义查重之后、写 inbox 之前。
        # 2026-12-03 改：不再"任一批失败就清空全部并中断"。
        # 原写法是 `verdicts={}; break`，实测代价是——前面几批已经判好的结果一起作废，
        # 一次网关抖动就把整轮退回纯词表，日志里连续几轮 30/22/35 条全回落。
        # 现在逐批累计，失败的批次只影响自己那几条（它们没有 verdict，自然走规则路径）。
        verdicts: dict[int, tuple[str, str]] = {}
        # 2026-12-07（T-334）：每批 6 → 20。
        # 实测 6 条一批要 13 秒（flash 模型，含往返），60 条分 10 批 = 130 秒，
        # 占了整轮 192 秒的三分之二 —— 分诊卡在这里，不是卡在查重。
        # 20 条一批是这套判官最原始的设计上限（见上面 2026-11-29 那段），
        # 当初缩到 6 是为了容错；但 12-03 已经把"失败整批作废"改成逐批累计，
        # 单批失败只影响自己那 20 条，风险已经不需要靠小批来兜。
        _batch = 20
        for _start in range(0, len(kept), _batch):
            _chunk = kept[_start:_start + _batch]
            _res = self._model_triage_verdicts(_chunk)
            if _res is None:
                log.warning("short_triage model judge unavailable for %s items "
                            "(batch %s of %s), they fall back to rule path",
                            len(_chunk), _start // _batch + 1,
                            (len(kept) + _batch - 1) // _batch)
                continue
            verdicts.update(_res)

        written: list[str] = []
        model_kept = 0
        model_dropped = 0
        instr_written = 0
        model_instr = 0
        for item in kept:
            if not ids_mode and len(written) >= int(limit):
                break
            _stage, _score, _why = "rule", round(sims.get(item["id"], 0.0), 4), "board-expiring"
            _vkind = ""
            # 2026-11-30：主人的指令句直接落库，而且**排在模型判定之前**。
            # 第一版写在模型判定后面，实测被 `model_dropped` 先 continue 掉了——
            # 模型说"这不是知识"就丢，可指令不是知识，是"要干的活"，丢了就是丢活。
            _is_instr = self._looks_like_instruction(item["content"])
            if _is_instr:
                if not apply:
                    instr_written += 1
                    continue
                # 2026-12-01：不再进长期库（原 remember(scope='ops', kind='note', imp=0.25)）。
                # 原设计的理由是"指令不是知识，是'要干的活'，丢了就是丢活"，所以落长期库。
                # 实测代价：14 小时攒了 67 条，内容原样就是主人当场说的话（"1，可以 2。所有
                # 入口都加"、"网站密码改成***"），按 scope=ops 权重参与每轮检索，等于把待办
                # 塞进知识库，每轮都要捞出来再丢掉。
                # 指令确实不能丢，但它的家是白板（short_talk）不是长期库：长期库该答"我提炼
                # 过什么"，白板才留"他到底怎么说的"。这里只确保原话在白板里（同一句已经在的
                # 会被 short_add 的幂等窗跳过，不会重复写）。
                try:
                    self.short_add([{
                        "content": item["content"],
                        "role": "user",
                        "client": item["client"],
                        "seg": "instruction",
                        "ts": item["ts"],
                        "talker": "owner",
                        "meta": {"from": "triage", "short_id": item["id"]},
                    }])
                    written.append("short:" + str(item["id"]))
                    instr_written += 1
                    continue
                except Exception:
                    log.exception("instruction keep-alive failed for short %s", item["id"])
            _v = verdicts.get(item["id"])
            _vtitle = ""
            if _v is not None:
                _verdict, _vkind, _reason = _v[0], _v[1], _v[2]
                _vtitle = _v[3] if len(_v) > 3 else ""
                if _verdict == "chatter":
                    # 碎话：不进待审池，计 model_dropped（triage_at 照打，下轮不再判）
                    model_dropped += 1
                    continue
                if _verdict == "instruction":
                    # 2026-11-30：模型判"这是要干的活"——不再指望词表。
                    # 词表漏过「给她用」「要有自己的判断」两条，都是当场漏的。
                    # 2026-12-01：落点同词表路径，改为只留白板、不进长期库（理由见上面 3777 行）。
                    model_instr += 1
                    if not apply:
                        instr_written += 1
                        continue
                    try:
                        self.short_add([{
                            "content": item["content"],
                            "role": "user",
                            "client": item["client"],
                            "seg": "instruction",
                            "ts": item["ts"],
                            "talker": "owner",
                            "meta": {"from": "triage", "short_id": item["id"],
                                     "routed_by": "model"},
                        }])
                        written.append("short:" + str(item["id"]))
                        instr_written += 1
                        continue
                    except Exception:
                        log.exception("model instruction keep-alive failed for short %s", item["id"])
                        # 留白板失败就退回待审池，别把这件活弄丢
                else:
                    model_kept += 1
                    _stage, _score = "model", 0.8  # 碎话对应 0.2，但碎话不写 inbox，仅计数
                    _why = ("模型判定:" + _reason)[:120]
            if not apply:
                continue
            try:
                iid = "inb_" + uuid.uuid4().hex[:16]
                now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                body_txt = item["content"][:2000]
                self.db.execute(
                    "INSERT OR IGNORE INTO inbox(id, ts, content, content_hash, scope, source,"
                    " actor, gate_score, gate_reason, gate_stage, status, meta) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (iid, now, body_txt,
                     hashlib.sha256(body_txt.encode("utf-8")).hexdigest(),
                     "free", "short-triage", actor, _score, _why,
                     _stage, "pending",
                     json.dumps({"short_id": item["id"], "said_at": item["ts"],
                                 "client": item["client"],
                                 # 2026-12-07（T-354）：谁说的。原来只有正文，判官只能猜「我」指谁，
                                 # 实测把群友抢名号的话记成了她的角色设定。owner=主人，其余是 QQ 号。
                                 "talker": str(item.get("talker") or ""),
                                 "nearest_sim": round(sims.get(item["id"], 0.0), 4),
                                 # 2026-11-30：类目和标题也存进来，promote 时才不丢。
                                 # inbox 表没有这两列，只能走 meta；inbox_tool 的 promote 会读。
                                 "kind": _vkind or "",
                                 # 2026-12-07（T-349）：改用判官提炼的一句话；
                                 # 判官没给（回落规则路径/旧格式）时仍按原样截断，不退化。
                                 "title": (_vtitle or body_txt)[:40],
                                 "tags": []},
                                ensure_ascii=False)),
                )
                self.db.commit()
                written.append(iid)
            except Exception:
                log.exception("triage inbox insert failed for short %s", item["id"])

        # 判过的打戳，避免同一条在"还剩 6 小时→真正过期"这段窗口里被判十几遍。
        # 只在 apply=True 时落库：试跑（apply=False）不能把真实数据标成已判，否则正式跑就漏了。
        marked = 0
        triaged_ids = [d["id"] for d in dropped] + [c["id"] for c in candidates]
        if apply and triaged_ids:
            try:
                ph = ",".join("?" * len(triaged_ids))
                self.db.execute(
                    "UPDATE short_talk SET triage_at = ? WHERE id IN (%s)" % ph,
                    [datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")] + triaged_ids,
                )
                self.db.commit()
                marked = len(triaged_ids)
            except Exception:
                log.exception("triage mark failed")

        out = {"apply": bool(apply), "lead_hours": float(lead_hours),
               "scanned": len(rows), "dropped": len(dropped),
               "candidate": len(candidates), "kept": len(kept),
               "already_known": len(dups), "written": len(written),
               "instruction": instr_written,
               "model_instruction": model_instr,
               "marked": marked,
               "model_kept": model_kept, "model_dropped": model_dropped,
               "written_ids": written[:20], "dups": dups[:10],
               "drop_reasons": dropped[:10]}
        try:
            self.db.oplog(
                op="short_triage", target="short_talk",
                # 2026-12-07（T-361）：把 instruction / model_instruction 也落进账本。
                # 起因：这两个数在返回值里一直有，落盘的 10 个字段里却没有 ——
                # 于是「3011 条候选、模型只判 164 条」这事查了半天才明白剩下的是
                # 被当活儿办掉、只留白板不进库。数字不落盘＝这个漏斗不存在。
                detail={k: out[k] for k in ("apply", "scanned", "dropped", "candidate",
                                            "kept", "already_known", "written", "marked",
                                            "instruction", "model_instruction",
                                            "model_kept", "model_dropped", "lead_hours")},
                actor=actor,
            )
        except Exception:
            log.exception("triage oplog failed")
        return out

    def short_purge(self, *, apply: bool = True, archive_days: float | None = None,
                    actor: str = "scheduler") -> dict[str, Any]:
        """清过期流水。apply=False 只报数，用于上线前试跑。

        2026-11-27（记忆分层阶段一）：删之前先把到期条目搬进 short_archive。
        纪律是「先搬后删、同一个事务」：搬迁失败就整体回滚、白板一条不删——
        宁可白板多留半小时，不可丢原话。
        归档保留期默认 90 天（policy: short.archive_days 可覆盖），到期真删。

        留痕：每一轮（含 n=0 的空跑）都写一条 oplog(op="short_purge")；
        归档+删除提交成功后写 ok=true，搬失败回滚路径写 ok=false。
        dup_skipped = candidate - archived，即被唯一索引 uq_sarch 顶掉、
        没能入档的条数（不改索引，只把吞条数量显性化）。
        """
        cutoff = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        pol = self.db.policy()
        if archive_days is None:
            try:
                archive_days = float(pol.get("short.archive_days") or 90)
            except (TypeError, ValueError):
                archive_days = 90.0
        archive_days = max(1.0, float(archive_days))

        n = self.db.q1("SELECT count(*) AS n FROM short_talk WHERE expire_at <= ?", (cutoff,))["n"]
        archived = 0
        expired_archive = 0
        ok = True
        purge_error = None
        if apply:
            if n:
                with self.db.lock:
                    try:
                        cur = self.db.execute(
                            "INSERT OR IGNORE INTO short_archive "
                            "(ts, client, role, content, session_id, seg, expire_at, meta, talker, archived_at, proj) "
                            "SELECT ts, client, role, content, session_id, seg, expire_at, meta, talker, ?, proj "
                            "FROM short_talk WHERE expire_at <= ?",
                            (cutoff, cutoff),
                        )
                        archived = int(cur.rowcount or 0)
                        self.db.execute("DELETE FROM short_talk WHERE expire_at <= ?", (cutoff,))
                        self.db.commit()
                    except Exception as exc:  # 搬失败就不删，白板本轮保持原样
                        try:
                            self.db.rollback()
                        except Exception:
                            pass
                        ok = False
                        purge_error = str(exc)
                        log.warning("short_purge archive failed, kept %s rows: %s", n, exc)
                        self.db.oplog("short_purge", "", {
                            "ok": False,
                            "candidate": n,
                            "archived": archived,
                            "deleted": 0,
                            "dup_skipped": max(0, n - archived),
                            "archive_expired": expired_archive,
                            "cutoff": cutoff,
                            "archive_days": archive_days,
                            "apply": apply,
                            "error": purge_error,
                        }, actor=actor)
                        raise
            # 归档到期真删：独立事务，失败不影响白板清理
            old_cut = (datetime.now(timezone.utc)
                       - timedelta(days=archive_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
            try:
                with self.db.lock:
                    cur2 = self.db.execute(
                        "DELETE FROM short_archive WHERE archived_at < ?", (old_cut,))
                    expired_archive = int(cur2.rowcount or 0)
                    self.db.commit()
            except Exception as exc:
                log.warning("short_archive expire failed: %s", exc)
                purge_error = str(exc)
        deleted = n if apply else 0
        self.db.oplog("short_purge", "", {
            "ok": ok,
            "candidate": n,
            "archived": archived,
            "deleted": deleted,
            "dup_skipped": max(0, n - archived),
            "archive_expired": expired_archive,
            "cutoff": cutoff,
            "archive_days": archive_days,
            "apply": apply,
            **({"error": purge_error} if purge_error else {}),
        }, actor=actor)
        return {"candidate": n, "deleted": deleted, "archived": archived,
                "archive_expired": expired_archive, "archive_days": archive_days,
                "cutoff": cutoff}

    def short_archive_list(
        self,
        *,
        day: str | None = None,
        client: str | None = None,
        talker: str | None = None,
        q: str | None = None,
        limit: int = 200,
        all_talkers: bool = False,
    ) -> dict[str, Any]:
        """翻原话归档。默认只看 owner 这条线，all_talkers=True 才跨对象。

        2026-11-27（记忆分层阶段一）：归档是只读的事实来源，给"昨天/前天说过什么"
        和"换算法重放"用。q 是纯文字包含匹配，零模型成本。
        """
        limit = max(1, min(int(limit or 200), 2000))
        if not all_talkers and not (talker and str(talker).strip()):
            talker = "owner"
        clauses: list[str] = []
        params: list[Any] = []
        if day:
            clauses.append("ts LIKE ?")
            params.append(str(day)[:10] + "%")
        if client:
            clauses.append("client = ?")
            params.append(str(client)[:40])
        if q:
            clauses.append("content LIKE ?")
            params.append("%" + str(q)[:200] + "%")
        if talker:
            who = [t.strip() for t in str(talker).split(",") if t.strip()]
            if who:
                clauses.append("talker IN (" + ",".join("?" * len(who)) + ")")
                params.extend(who)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = self.db.q(
            "SELECT id, ts, client, role, content, session_id, seg, meta, talker, archived_at "
            "FROM short_archive" + where + " ORDER BY ts DESC, id DESC LIMIT ?",
            params + [limit],
        )
        items = _mark_src([dict(r) for r in rows])
        items.reverse()
        total = self.db.q1("SELECT count(*) AS n FROM short_archive" + where, tuple(params))["n"]
        return {"count": len(items), "total": total, "items": items}

    def short_restore(
        self,
        *,
        aid: int,
        to: str = "short",
        timeout_hours: float | None = None,
    ) -> dict[str, Any]:
        """把一条归档捞回来。to=short 回白板（重放用），to=inbox 送待审筐（等判定）。

        2026-11-27（记忆分层阶段一）：归档不是死档案。捞回白板是为了让提取器
        重新提一遍；送待审筐是为了人工过一眼再决定要不要进长期库。
        2026-11-29：捞回来的保留期跟着白板一起拉长（默认走 SHORT_TTL_HOURS）。
        """
        r = self.db.q1("SELECT * FROM short_archive WHERE id=?", (aid,))
        if not r:
            return {"ok": False, "reason": "not-found", "id": aid}
        to = (str(to or "short").strip() or "short").lower()
        now = datetime.now(timezone.utc)
        if to == "inbox":
            from uuid import uuid4
            iid = "inb_" + uuid4().hex[:16]
            with self.db.lock:
                self.db.execute(
                    "INSERT INTO inbox(id, ts, content, content_hash, scope, source, actor,"
                    " gate_score, gate_reason, gate_stage, status, meta)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (iid, now_iso(), r["content"], content_hash(r["content"]),
                     "default", "short-restore", "short-restore", 0.0, "restored-from-archive",
                     "manual", "pending",
                     json.dumps({"archive_id": aid, "orig_ts": r["ts"],
                                 "talker": r["talker"], "client": r["client"]},
                                ensure_ascii=False)),
                )
                self.db.commit()
            self.db.oplog("short_restore", iid, {"archive_id": aid, "to": "inbox"},
                          actor="short-restore")
            return {"ok": True, "to": "inbox", "inbox_id": iid, "archive_id": aid}
        if to != "short":
            return {"ok": False, "reason": "bad-target", "to": to}
        # 2026-11-30：保留期加下限。原来调用方传多少就按多少，persona 传 24、豆包传 72，
        # 服务端设计的一年根本落不了地（实测 1043 条里 413 条只活三天）。
        # 现在不管传多短，最少按 SHORT_TTL_HOURS（半年）算；要更长才需要显式传。
        ttl = max(float(SHORT_TTL_HOURS), float(timeout_hours or 0), 0.0005)
        # 2026-11-30：捞回来的也分角色——助手回复同样只留 15 天。
        if str(r["role"] or "") == "assistant":
            ttl = min(ttl, float(SHORT_TTL_HOURS_ASSISTANT))
        expire = (now + timedelta(hours=ttl)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self.db.lock:
            cur = self.db.execute(
                "INSERT INTO short_talk (ts, client, role, content, session_id, seg, expire_at, meta, talker, proj) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (now.strftime("%Y-%m-%dT%H:%M:%SZ"), r["client"], r["role"], r["content"],
                 r["session_id"], r["seg"], expire, r["meta"], r["talker"],
                 (r["proj"] if "proj" in r.keys() else None)),
            )
            self.db.commit()
        self.db.oplog("short_restore", str(cur.lastrowid), {"archive_id": aid, "to": "short"},
                      actor="short-restore")
        return {"ok": True, "to": "short", "short_id": cur.lastrowid,
                "archive_id": aid, "expire_at": expire}

    def short_segments(self, *, gap_minutes: float = 30.0, limit: int = 40) -> list[dict[str, Any]]:
        """按"静默 gap_minutes 即切段"把未过期流水切段，供生成摘要用。"""
        gap = max(1.0, float(gap_minutes or 30.0)) * 60.0
        r = self.short_read(limit=2000, include_expired=False)
        items = r.get("items") or []
        segs: list[dict[str, Any]] = []
        cur: dict[str, Any] | None = None
        prev: datetime | None = None
        for it in items:
            try:
                t = datetime.fromisoformat(str(it["ts"]).replace("Z", "+00:00"))
            except Exception:
                t = datetime.now(timezone.utc)
            if cur is None or prev is None or (t - prev).total_seconds() > gap:
                cur = {"start": it["ts"], "end": it["ts"], "count": 0,
                       "clients": set(), "lines": []}
                segs.append(cur)
            cur["end"] = it["ts"]
            cur["count"] += 1
            cur["clients"].add(it.get("client") or "")
            cur["lines"].append(f"{it.get('role') or 'user'}: {it.get('content') or ''}")
            prev = t
        for s in segs:
            s["clients"] = sorted(c for c in s["clients"] if c)
            s["lines"] = s["lines"][-40:]
        return segs[-max(1, int(limit or 40)):]
