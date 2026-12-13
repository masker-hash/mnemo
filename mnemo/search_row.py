"""search_row

行级小工具：标题命中、原文回声、raw 拼接、列裁剪、取行、问句词、匹配分。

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


class RowMixin:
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
            # 2026-12-14 性能：这段原先把整张 short_talk 做六次 content LIKE 全表扫，
            # 再按命中数排序，实测 54 毫秒、扫一万七千行最后只返回两三行。
            # 问句切出来的词全是两字时改走 short_gram 倒排：两字词与子串匹配严格等价
            # （建表时已用 1074 = 1074 验过），命中数由一次 COUNT(*) 算出，
            # 排序键与原来逐项相同（命中数、是否主人、时间倒序）。
            # 词不是全两字、或出现重复词（重复词在原 SQL 里会被重复计分）时，
            # 原样走老路径，保证改动不会悄悄改变召回。
            _gs = [t for t in terms if len(t) == 2 and not any(ch.isspace() for ch in t)]
            # 2026-12-14 修：short_gram 的建表迁移还没落地，表不在时上面那段会抛
            # no such table，整条旁路被 except 吞成 []。实测日志里就是
            # "raw_echo failed: no such table: short_gram"。缺表时退回 LIKE 老路径。
            if _gs:
                try:
                    _has_gram = int(self.db.q1(
                        "SELECT COUNT(*) AS n FROM sqlite_master "
                        "WHERE type='table' AND name='short_gram'")["n"] or 0) > 0
                except Exception:              # noqa: BLE001
                    _has_gram = False
                if not _has_gram:
                    _gs = []
            if _gs and len(_gs) == len(terms) and len(set(terms)) == len(terms):
                _inq = ",".join("?" * len(_gs))
                rows = self.db.q(
                    "WITH g AS (SELECT sid, COUNT(*) AS hits FROM short_gram "
                    "WHERE gram IN (" + _inq + ") GROUP BY sid) "
                    "SELECT t.ts, t.client, t.role, t.talker, t.content "
                    "FROM short_talk t JOIN g ON g.sid = t.id "
                    "WHERE t.expire_at > ? AND t.role != 'digest' AND g.hits >= ? "
                    "ORDER BY g.hits DESC, (t.role = 'user') DESC, t.ts DESC LIMIT ?",
                    list(_gs) + [now_iso(), need, max(1, int(limit))],
                )
            else:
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
        # 2026-12-13（0.6.50）：embedding_large 列已删，白名单里也就只剩 embedding 要剔。
        # 老库若还没执行 DROP，这里仍按名字跳过——PRAGMA 动态取列的好处就在这。
        keep = [c for c in cols if c != "embedding"]
        sel = ", ".join(keep)
        type(self)._SEL_COLS[key] = sel
        return sel

    def _fetch_rows(self, ids: list[str], where: str, params: list[Any]) -> list[Any]:
        if not ids:
            return []
        # 分批 IN 查询，避免超长 SQL
        sel = self._select_cols()
        # 2026-12-14 性能：这条按 id 取行的查询，规划器会挑 idx_mem_state_scope(state=?)
        # 走"先按状态扫三千多条再逐条比对 id"，而不是按主键 200 次点查。
        # 实测 17.21 毫秒 → 1.24 毫秒（14 倍），取全字段 19.44 → 2.93 毫秒。
        # 做法是给状态条件打上单目加号 "＋state"，它是 SQLite 官方用来
        # 阻止规划器使用该列索引的写法，值不变、语义不变（实测筛选出来的行数不变）。
        # 只在本函数里改：别的查询没有 id 列表，打了加号会退化成全表扫，反而更慢。
        w = where.replace("state IN (", "+state IN (")
        out = []
        for i in range(0, len(ids), 200):
            chunk = ids[i : i + 200]
            rows = self.db.q(
                f"SELECT {sel} FROM memory WHERE {w} AND id IN (%s)" % ",".join("?" * len(chunk)),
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
                     weights: dict[str, float] | None = None,
                     normalized: bool = False) -> tuple[float, list[str]]:
        """命中得几分：按词的区分度加权算覆盖率，整串出现额外加分。

        2026-11-27 二次修：初版用「命中词数 / 总词数」，实测病在两点——
        (1) 问句拆出来的碎片词（如「出问」）库里根本没有，却照样占分母，
            把真正命中的词压成低覆盖率；
        (2) 常见词（「问题」出现 22/368 条）和稀有词（「回收」只有 1 条）
            给同样权重，导致只命中一个泛词也进前排。
        现在按 df 给权重（越稀有越重），单命中再乘 0.65 逼到后排。
        """
        # 2026-12-14：调用方（白板打分）已经做过同样的归一化，再算一遍纯属白烧。
        # 加 normalized=True 跳过，行为不变（结果逐字相同）。
        c = str(content or "") if normalized else re.sub(r"\s+", "", str(content or "")).lower()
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
