"""自我升级 / 成长引擎。

"成长"在这个库里不是一句口号，而是四条可落地、可验证的机制：

1) 巩固（Reflection / Consolidation）—— 借鉴 Generative Agents 的 reflection 与
   A-MEM 的 memory evolution：把同一主题的多条零散记忆聚成一个更高阶的"洞察"，
   原条目保留（可溯源）但标注 consolidated_into，不再重复占用检索位。
   聚类用向量连通分量（余弦阈值默认 0.72，可调），不依赖 LLM 也能跑；
   配置了本地 LLM（如 NAS 上的 magpie 网关）则用它写更好的摘要，失败自动回落
   到确定性抽取式摘要 —— 成长能力不能因为模型挂了而停摆。

2) 冲突消解 —— 借鉴 Graphiti 的双时态：新事实与旧事实高度相似但带"改成/不再"
   等否定信号时，建 supersedes 边、写 valid_to，旧事实退出检索但不删除。

3) 程序性记忆晋升 —— 对应"技能"式成长：procedure 类记忆被反馈为有用 ≥2 次即提
   升重要性，≥3 次自动钉住（pinned），进入免疫区；被判定无用则降权。

4) 策略自调 —— 依据 feedback 的命中率，按 kind / source 维度微调检索权重
   （0.7~1.3 之间，小步长、有样本门槛），相当于给检索器做在线 bandit。

触发方式：
   - 写入累计到 MNEMO_GROW_EVERY（默认 20 条）自动后台跑；
   - cron 每天 03:30 跑 `mnemo grow`；
   - 手动 POST /v1/grow。
"""
from __future__ import annotations

import json
import logging
import re
import time
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import numpy as np

from .db import now_iso
from .embed import unpack
from .text import content_hash, summarize_extract

log = logging.getLogger("mnemo.grow")

# 聚合结果的"空话"特征：素材里根本没有这个主题，生成端会写这类话。
# 命中就放弃这条聚合，不写库。
_NULL_SUMMARY = re.compile(
    r"材料未涉及|无法据此概括|无法概括|没有涉及|未提及|无从判断|"
    r"没有相关信息|不足以概括|信息不足|无法判断"
)


class GrowthEngine:
    def __init__(self, store):
        self.store = store
        self.db = store.db
        self.s = store.s
        self._llm_dead = False

    # ------------------------------------------------------------------ LLM（可选）
    def _llm_summary(self, texts: list[str], theme: str) -> str | None:
        if not (self.s.llm_url and self.s.llm_model):
            return None
        if self._llm_dead:
            # 本轮已经失败过就不再逐簇重试：网络不通时 8 个簇 × 25 秒会让巩固拖到几分钟
            return None
        # 2026-12-03：原来把 12 条全文塞进 prompt、25 秒超时，实测必超时——
        # 超时后 _llm_dead=True，后面所有簇一起走回落，拼出来全是重复的小标题。
        # 现在每条截 300 字、最多 8 条，超时放到 60 秒，失败再试一次。
        seg = [t[:300] for t in texts[:8]]
        prompt = (
            "你是记忆库的巩固模块。把下面这些零散记忆合并成一条长期有效的洞察，"
            "要求：1) 保留关键数字/型号/路径等硬事实；2) 不超过 300 字；3) 不要臆造；"
            f"4) 先用一句主题句概括「{theme}」。只输出正文，不要重复小标题。\n\n"
            + "\n".join(f"- {t}" for t in seg)
        )
        body = json.dumps(
            {
                "model": self.s.llm_model,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.2,
                "max_tokens": 400,
            }
        ).encode("utf-8")
        url = self.s.llm_url.rstrip("/")
        if not url.endswith("/chat/completions"):
            url += "/chat/completions"
        req = urllib.request.Request(url, data=body, method="POST")
        req.add_header("Content-Type", "application/json")
        if self.s.llm_key:
            req.add_header("Authorization", "Bearer " + self.s.llm_key)
        for attempt in (1, 2):
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                return (data["choices"][0]["message"]["content"] or "").strip() or None
            except Exception as exc:
                log.warning("llm summary failed (%s) attempt %d", exc, attempt)
                if attempt == 2:
                    self._llm_dead = True
                    return None

    # ------------------------------------------------------------------ 主流程
    def run(self, reason: str = "manual", dry: bool = False, consolidate: bool = True) -> dict[str, Any]:
        t0 = time.time()
        self._llm_dead = False
        policy = self.db.policy()
        cluster_th = float(policy.get("grow_cluster_threshold", self.s.grow_cluster_threshold))
        # 2026-12-03：簇成员上限。实测阈值 0.72 + 实体并查集会把 253 条"铁律"连成一片，
        # 直接聚就是重演 11-29 那次 143 条错聚。超过上限的簇一律跳过，不聚。
        cmax = int(policy.get("grow_cluster_max", 10) or 10)
        actions = {"clusters": 0, "insights": 0, "superseded": 0, "promoted": 0, "policy_updates": 0}
        note: list[str] = []

        # 2026-12-01：拆两档。consolidate=True 才产【聚合】条（唯一会新增记忆的动作）；
        # consolidate=False 只跑三件安全动作（冲突消解 / 程序性晋升 / 权重自调），
        # 它们不新增任何条目，只处理既有数据。
        # 11-28 为了治【聚合】条的质量问题，把整条 grow 从定时器里注释掉，
        # 等于四条机制一起停两天——把"一条机制有问题"当成"整条链路有问题"。
        # 副本库实测：三件在现库上跑，状态变化 0 条、edge 3577→3577、active 706 不变。
        candidates = self._candidates() if consolidate else []
        clusters = self._cluster(candidates, cluster_th, cmax) if consolidate else []
        groups_all = [c for c in clusters if 3 <= len(c) <= cmax]
        actions["clusters"] = len(groups_all)
        oversize = [c for c in clusters if len(c) > cmax]
        if oversize:
            # 大簇不聚，但把尺寸记下来，方便判断是阈值太松还是实体连线太泛
            actions["oversize_skipped"] = [len(c) for c in oversize[:8]]

        # 2026-11-30：干跑（预览）。只算候选与聚类，不写库、不插 reflection、不重置计数。
        # 给桌面端看「这次整理会合并哪些」，真正执行仍走主端点。
        if dry:
            groups = groups_all
            preview = []
            for g in groups[:8]:
                preview.append({
                    "size": len(g),
                    "scope": g[0].get("scope"),
                    "ids": [m["id"] for m in g],
                    "titles": [str(m.get("title") or "")[:40] for m in g[:4]],
                })
            return {
                "dry": True,
                "reason": reason,
                "candidates": len(candidates),
                "cluster_threshold": cluster_th,
                "clusters_ge3": len(groups),
                "preview": preview,
                "would_then": ["冲突消解", "程序性记忆晋升", "检索权重微调"],
                "note": "干跑：只算候选与聚类，未写库。真跑走主端点 POST /v1/grow（不带 dry）。",
                "took_ms": int((time.time() - t0) * 1000),
            }

        # 2026-12-05（T-1205-104）：聚合改为「只算不写」。
        # 证据：1013 条候选聚出 110 个合格簇，但簇内最小余弦 p50 只有 0.73，前 8 簇把
        # 「铁律·安装目录 / 记忆架构 / C 盘 / 下载走 Motrix」揉成一簇，110 个簇里 101 个
        # 共享实体为 0 —— 这是中文技术写法的文体相似，不是主题相似。另一头，全库 14910 条
        # 里真实记忆只有 1271 条、cos≥0.95 的近重复仅 63 条、完全重复 1 对：也没有
        # 「多条归纳成一条」的空间。历史上去掉的 497 条 insight 就是这么灌进去的。
        # 默认只把候选组写进 oplog（op=grow_preview），要真落库把 grow_auto_consolidate 设 true。
        auto_cons = bool(policy.get("grow_auto_consolidate", False))
        if auto_cons:
            for members in groups_all[:8]:
                created = self._consolidate(members)
                if created:
                    actions["insights"] += 1
        elif groups_all:
            preview = []
            for mm in groups_all[:8]:
                Vg = np.vstack([x["vec"] for x in mm])
                Sg = Vg @ Vg.T
                iu = np.triu_indices(len(mm), 1)
                preview.append({
                    "size": len(mm),
                    "scope": mm[0].get("scope"),
                    "min_cos": round(float(Sg[iu].min()), 3),
                    "titles": [str(x.get("title") or "")[:30] for x in mm[:4]],
                })
            actions["consolidate_skipped"] = len(groups_all)
            actions["consolidate_preview"] = preview
            try:
                self.db.oplog("grow_preview", "", {"groups": preview, "applied": False},
                              actor="system")
            except Exception as exc:
                log.warning("grow_preview oplog failed: %s", exc)

        actions["superseded"] = self._resolve_conflicts()
        promo = self._promote_procedures()
        actions["promoted"] = promo["promoted"]
        if promo["skipped"]:
            actions["promoted_note"] = promo["skipped"]
        tune = self._tune_policy()
        actions["policy_updates"] = tune["tuned"]
        if tune["skipped"]:
            # 把"为什么没调"写进 actions 和 reflection.summary：不然日志里只有一句
            # "调整 0 项权重"，看不出是真没人反馈还是算完不用调。
            actions["policy_note"] = tune["skipped"]

        rid = "refl_" + uuid.uuid4().hex[:12]
        summary = (
            f"巩固 {actions['insights']} 条洞察，处理冲突 {actions['superseded']} 组，"
            f"晋升 {actions['promoted']} 条程序性记忆，调整 {actions['policy_updates']} 项权重"
        )
        if actions.get("consolidate_skipped"):
            notes_extra = ("另有 %d 组候选只记了预览、未入库"
                           "（grow_auto_consolidate=false）" % actions["consolidate_skipped"])
        else:
            notes_extra = None
        notes = [actions[k] for k in ("promoted_note", "policy_note") if actions.get(k)]
        if notes_extra:
            notes.append(notes_extra)
        if notes:
            summary += "（" + "；".join(notes) + "）"
        with self.store._lock:
            self.db.execute(
                "INSERT INTO reflection(id, ts, kind, summary, input_ids, output_id, stats, status) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (rid, now_iso(), reason, summary, json.dumps([]), None,
                 json.dumps({**actions, "candidates": len(candidates)}, ensure_ascii=False), "done"),
            )
            self.db.oplog("grow", rid, {**actions, "reason": reason}, actor="system")
            self.db.set_meta("last_grow_at", now_iso())
            self.db.commit()
        self.store.writes_since_grow = 0
        self.db.set_meta("writes_since_grow", "0")

        return {
            "reflection_id": rid,
            "reason": reason,
            "actions": actions,
            "summary": summary,
            "llm": "on" if (self.s.llm_url and self.s.llm_model) else "off",
            "took_ms": int((time.time() - t0) * 1000),
        }

    # ------------------------------------------------------------------ 候选与聚类
    def _candidates(self) -> list[dict[str, Any]]:
        # 2026-12-01 质量门：event 是一次性流水，短于 grow_min_chars 的碎话
        # 也不该被"巩固成洞察"。实测原候选 221 条里 77% 是 <200 字的随口话，
        # 聚出来的簇是「晚上了不要问我」×2 和抖音分享链接，产出的洞察 70% 后来被删。
        since = (datetime.now(timezone.utc) - timedelta(days=45)).strftime("%Y-%m-%dT%H:%M:%SZ")
        # 2026-12-05（T-1205-103）：哪些 kind 不进聚合候选。默认排除文档切片。
        _ex = self.db.policy().get("grow_exclude_kinds", ["doc_chunk"])
        if isinstance(_ex, str):
            _ex = [x.strip() for x in _ex.split(",") if x.strip()]
        exclude_kinds = [str(x) for x in (_ex or [])]
        kind_ph = (" AND kind NOT IN (%s) " % ",".join("?" * len(exclude_kinds))) if exclude_kinds else " "
        rows = self.db.q(
            "SELECT id, kind, scope, title, content, importance, entities, embedding, created_at FROM memory "
            "WHERE state IN ('active','cold') AND consolidated_into IS NULL AND superseded_by IS NULL "
            "AND kind NOT IN ('insight','event') AND length(content) >= ? "
            "AND created_at >= ? AND embedding IS NOT NULL "
            # 2026-12-03：索引台账专吃 0.25 降权，一旦聚成 insight（source=reflection，权重 0.9）
            # 等于把该压下去的东西洗成高权重前排。台账一律不进聚合候选。
            "AND (source IS NULL OR source NOT IN ('index-ledger','gallery-index')) "
            # owner 是"人的事实"区，恒定满分、不清库不衰减，聚成洞察会把事实塌成摘要
            # share/gallery 是扫描器的写入区：图库扫一遍就进来几百条图片描述，
            # 聚合引擎把它们当成"知识"揉成【聚合·share】洞察，还会把权重洗到 0.9。
            # 2026-12-03 晚手删了 54 条这类洞察（全是 scope=ops / source=reflection /
            # 标题带【聚合·share】），根子就在候选池没排除扫描区。
            "AND (scope IS NULL OR scope NOT IN ('owner','share','gallery')) "
            # 2026-12-03：离线基准语料（bench:<名字>:<样本>）同样不进聚合候选。
            # 那是公开数据集的对话轮，聚成"洞察"等于把别人家的聊天洗成主人的知识，
            # 而且 5882 条会把 LIMIT 1500 的候选池直接挤满，真记忆一条都排不上。
            "AND (scope IS NULL OR scope NOT GLOB 'bench:*') "
            # 2026-12-05（T-1205-103）：文档切片不参与聚合。实测 1500 条候选里 1308 条是
            # doc_chunk（edgeever 切片），把 LIMIT 挤满，结论型记忆只剩 192 条还排不上；
            # 切片聚成「洞察」也只是把原文摘一遍，不产生增量知识。
            + kind_ph +
            "ORDER BY importance DESC, created_at DESC LIMIT 1500",
            (int(self.db.policy().get("grow_min_chars", 100) or 100), since) + tuple(exclude_kinds),
        )
        out = []
        for r in rows:
            v = unpack(r["embedding"])
            if len(v) == self.s.embed_dim:
                out.append({**dict(r), "vec": np.asarray(v, dtype=np.float32)})
        return out

    def _cluster(self, cands: list[dict[str, Any]], threshold: float,
                 cap: int = 10) -> list[list[dict[str, Any]]]:
        """混合聚类：向量近邻 ∪ 同实体，再做连通分量。

        为什么不是纯余弦阈值：同一主题的不同侧面（工艺、报价、注意事项）余弦常在
        0.60 至 0.70，纯阈值要么永远不聚、要么阈值一降就把不相干的并进来。实体是更硬的
        锚点：用"出现 2 到 6 次"的实体做并查集合并，既抓住同主题，也避免 NAS 这种高频词变成大杂烩。
        """
        from collections import Counter, defaultdict

        n = len(cands)
        if n == 0:
            return []
        parent = list(range(n))

        def find(x: int) -> int:
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        def union(a: int, b: int) -> None:
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[rb] = ra

        # 1) 向量近邻
        vecs = np.vstack([c["vec"] for c in cands])
        sims = vecs @ vecs.T
        for i in range(n):
            for j in range(i + 1, n):
                if sims[i, j] >= threshold:
                    union(i, j)

        # 2) 同实体（限 2 到 4 次、且语义不能离题太远，避免靠"团建""策略"这类词把不相干内容并成杂烩）
        ents = [set(self._ent_list(c)) for c in cands]
        freq: Counter[str] = Counter(e for s in ents for e in s)
        index: defaultdict[str, list[int]] = defaultdict(list)
        for i, s in enumerate(ents):
            for e in s:
                if 2 <= freq[e] <= 4 and 3 <= len(e) <= 24 and e not in self._GENERIC and not self._BAD_ENT.search(e):
                    index[e].append(i)
        for e, idxs in index.items():
            base = idxs[0]
            for k in idxs[1:]:
                # 实体只是锚点，仍要求基本的语义相关，防止枢纽词把无关记忆串成一条洞察
                if sims[base, k] >= 0.55:
                    union(base, k)

        groups: defaultdict[int, list[int]] = defaultdict(list)
        for i in range(n):
            groups[find(i)].append(i)
        raw = [[cands[i] for i in g] for g in groups.values()]

        # 3) 并查集会传递闭包，容易滚成巨簇；超过 8 条的再按向量细分一次，保证每条洞察主题集中
        members: list[list[dict[str, Any]]] = []
        for g in raw:
            if len(g) <= 8:
                members.append(g)
            else:
                members.extend(self._greedy(g, max(threshold, 0.76), cap))
        members.sort(key=lambda g: -len(g))
        return members

    @staticmethod
    def _greedy(cands: list[dict[str, Any]], threshold: float,
                cap: int = 10) -> list[list[dict[str, Any]]]:
        """簇内再聚：静态种子 + 满员封顶。

        2026-12-05 改（T-1205-103）。原实现每并入一条就把簇心往新成员方向拉一点
        （移动平均），链式累积下簇心会一路漂走：实测同一批 146 条，旧口径只出 1 个
        146 条的簇、合格（3~10 条）0 个；改成静态种子后出 75 簇、16 个合格簇。
        所以簇心只认种子向量，不再漂移。
        满员封顶与 grow_cluster_max 对齐，从源头保证不产生超上限的簇，
        而不是先造出巨簇、再在外层整簇跳过。
        """
        clusters: list[dict[str, Any]] = []
        for c in cands:
            v = c["vec"]
            best = None
            best_sim = -1.0
            for cl in clusters:
                if len(cl["members"]) >= cap:
                    continue
                sim = float(cl["centroid"] @ v)
                if sim > best_sim:
                    best_sim, best = sim, cl
            if best is not None and best_sim >= threshold:
                best["members"].append(c)
            else:
                clusters.append({"centroid": v.copy(), "members": [c]})
        return [cl["members"] for cl in clusters]

    def _consolidate(self, members: list[dict[str, Any]]) -> str | None:
        texts = [m["content"] for m in members]
        ents = sorted({e for m in members for e in (json.loads(m["entities"]) if isinstance(m["entities"], str) else m["entities"])})
        theme = self._theme(ents, members)
        # 幂等闸：同主题、成员高度重叠的聚合已经存在就不再生成，
        # 否则每 20 次写入触发一次 grow，同一个主题会被反复刷出重复洞察。
        if self._already_consolidated(theme, {m["id"] for m in members}):
            return None
        summary = self._llm_summary(texts, theme)
        if not summary:
            # 确定性回落：逐条取"首句"，避免把多篇拼成一段后出现跨条残句
            parts = []
            for m in members:
                seg = summarize_extract(m["content"], max_sentences=1, max_chars=130).strip()
                if seg and seg not in parts:
                    parts.append(seg)
            summary = " ".join(parts)[:520] or texts[0][:200]
        # 2026-12-03：空话闸。素材里没有这个主题时，生成端会老老实实写
        # 「材料未涉及 X，无法据此概括」，既没有信息量又白占一条前排位置
        # （实测 mem_b41f67b1a9b7437a「ipadapter｜材料未涉及 ipadapter」）。
        # 与其生成了再靠人肉清，不如这里直接不写。
        if _NULL_SUMMARY.search(summary):
            return None
        content = f"【聚合·{theme}】{summary}"
        max_imp = max(float(m["importance"]) for m in members)
        res = self.store.remember(
            content,
            kind="insight",
            scope=members[0].get("scope") or "default",
            title=self._title(theme, summary),
            tags=ents[:8],
            source="reflection",
            actor="growth",
            importance=min(1.0, max_imp + 0.15),
            meta={"cluster": [m["id"] for m in members], "reason": "consolidation",
                  "review": "pending"},
            trigger_grow=False,
        )
        iid = res["id"]
        ts = now_iso()
        # 2026-12-05（T-1205-98）：影子审核。insight 仍 active、照常可检索，
        # 只多挂一条 inbox 待审行，让"昨夜想到的东西"有人过目。
        queue_growth_review(
            self.db, iid, theme, [m["id"] for m in members], content,
            members[0].get("scope") or "default", min(1.0, max_imp + 0.15),
        )
        for m in members:
            self.db.execute("UPDATE memory SET consolidated_into=?, updated_at=? WHERE id=?", (iid, ts, m["id"]))
            self.store._upsert_edge(iid, m["id"], "derived", 0.8, "consolidated", ts)
        self.db.commit()
        return iid

    def _already_consolidated(self, theme: str, member_ids: set[str], overlap: float = 0.8) -> bool:
        """同主题、成员重叠 ≥overlap 的聚合已存在则跳过（grow 幂等）。"""
        try:
            rows = self.db.q(
                "SELECT meta FROM memory WHERE kind='insight' AND source='reflection' "
                "AND state='active' AND content LIKE ? LIMIT 20",
                (f"%【聚合·{theme}】%",),
            )
        except Exception:
            return False
        for r in rows:
            try:
                raw = r["meta"] if not isinstance(r, dict) else r.get("meta")
            except Exception:
                raw = None
            try:
                prev = set(json.loads(raw or "{}").get("cluster") or [])
            except Exception:
                prev = set()
            if prev and len(prev & member_ids) >= overlap * max(1, len(member_ids)):
                return True
        return False

    # ---- 名称生成：取"多数成员共有、且像主题词"的实体，剔除数字/哈希/路径/配置键之类噪声
    _BAD_ENT = re.compile(r"^[\d\.\,\-\s%]+$|[0-9a-f]{8}-[0-9a-f]{4}|[0-9a-f]{16,}|[%*/\\:=\n\"']|\.(json|jsonl|yml|yaml|md|py|js|ts|ps1|bat|toml|ini|log|db|txt)$|^\d+(\.\d+)?\s*(分钟|小时|秒|毫秒|天|日|周|月|年|个|条|次|张|元|块|MB|GB|KB|TB|米|克|斤|度)$|^[a-z][a-z0-9]*_[a-z0-9_]+$", re.I)
    _FM_LINE = re.compile(r"^\s*(---|[\w\-]{2,20}\s*:|\*\*|#|>)")
    # 这些词几乎出现在任何记忆里，拿它们做聚类锚点等于把整个库倒进一个簇
    _GENERIC = {
        "用户", "记忆", "文件", "系统", "项目", "主题", "策略", "方案", "文档", "内容",
        "问题", "结果", "方法", "时间", "工作", "配置", "安装", "测试", "服务", "数据",
        # 2026-12-01：scope 分区名不是主题。free/default 是杂项匣，拿来当
        # 主题会产出「free｜「free」」这种没有任何信息的聚合条（已实测 24 条）。
        "free", "default", "unknown",
    }

    @classmethod
    def _ent_list(cls, m: dict[str, Any]) -> list[str]:
        v = m.get("entities")
        try:
            v = json.loads(v) if isinstance(v, str) else v
        except Exception:
            v = []
        return [str(x).strip() for x in (v or []) if str(x).strip()]

    # 成员标题/正文里"一、二、3."这类序号，主题名里不该带
    _ORD = re.compile(r"^[（(]?(?:[一二三四五六七八九十百]+|[0-9]{1,2})[）)、.．:：]?\s*")

    @classmethod
    def _theme(cls, ents: list[str], members: list[dict[str, Any]]) -> str:
        from collections import Counter

        counts: Counter[str] = Counter()
        for m in members:
            for e in set(cls._ent_list(m)):
                counts[e] += 1
        good = [(n, e) for e, n in counts.items() if 3 <= len(e) <= 24 and not cls._BAD_ENT.search(e) and e.strip().lower() not in cls._GENERIC]
        if good:
            good.sort(key=lambda t: (-t[0], -len(t[1])))
            return cls._ORD.sub("", good[0][1]).strip() or good[0][1]
        # 退化：从成员正文里取第一行"正文"（跳过 YAML front-matter / 引用 / 标题符号）
        for m in members:
            for line in (m["content"] or "").splitlines():
                line = line.strip().lstrip("-*#> ").strip()
                line = cls._ORD.sub("", line).strip()
                if not line or cls._FM_LINE.match(line):
                    continue
                head = re.split(r"[。；;!?\n：:，,]", line)[0].strip()
                # 成员正文里的"标题｜正文"整行，取竖线前那段当主题
                head = re.split(r"[|｜丨│]", head)[0].strip()
                if len(head) >= 4:
                    return head[:20]
        return "未命名主题"

    @classmethod
    def _title(cls, theme: str, summary: str) -> str:
        """标题 = 主题 ｜ 摘要首句。

        2026-12-03：旧版直接拼，实测出「二、链条目｜二、链条目"看起来在降级…」这种
        自我重复——成员正文的小标题被当主题，摘要首句又把主题抄一遍。现在两头都先剥
        序号，首句再剪掉与主题重合的开头、去掉成员标题残片。
        """
        t = (theme or "").strip()
        # 主题本身可能带着"标题｜残片"的半截（成员正文整行被当主题），取竖线前那段
        if re.search(r"[|｜丨│]", t):
            t = re.split(r"[|｜丨│]", t)[0]
        t = cls._ORD.sub("", t).strip()
        first = re.split(r"[。；;!?\n]", (summary or "").strip())[0].strip()
        first = cls._ORD.sub("", first).strip()
        # 首句常带成员标题残片（"…abc123456，昵称「面具|我的抖音号沿用…"）：
        # 只有前半截是省略号残片时才切到竖线之后，正常带竖线的正文不动
        if re.search(r"[|｜丨│]", first):
            parts = re.split(r"[|｜丨│]", first)
            if len(parts) > 1 and (re.search(r"(…|\.\.\.|「|『)", parts[0]) or parts[0].rstrip()[-1:] in "，,、"):
                first = parts[-1]
        first = re.sub(r"^[…\.．·、，,\s]+", "", first).strip()
        # 剪掉首句开头与主题正文（主题去括号补注）重合的部分
        t_body = re.sub(r"[（(].*?[）)]", "", t).strip(" 　-—")
        if t_body:
            for k in range(min(len(t_body), len(first)), 1, -1):
                if first[:k].lower() == t_body[:k].lower():
                    first = first[k:].lstrip("：:，,、 　")
                    break
        first = first.rstrip("，,、：: ")
        if not first:
            return (f"聚合洞察 · {t}" if t else "聚合洞察")[:60]
        out = f"{t}｜{first}" if t else first
        return out[:59] + "…" if len(out) > 60 else out

    # ------------------------------------------------------------------ 冲突消解
    def _resolve_conflicts(self) -> int:
        """消解冲突，返回处理组数。

        第一优先：消费 conflict 表里 LLM 已判定为 verdict='conflict' 的对。
        （此前这套判定完全不被读取 —— 405 条 judged 里 2 条真冲突，一次都没被处理过。）

        安全原则：**绝不按"时间新=正确"覆盖**。
        实测反例：显卡那条 conflict 的 new_id 是「更正为 7900 XTX」，它本身才是误记
        （真机 WMI 实测是 6700 XT 12GB），早已被 deleted。若按"较新就 supersede"处理，
        会把正确的 6700 XT 隐藏掉、把错记的 7900 XTX 当权威。

        所以判定顺序是：
          一侧已 deleted / 缺失 / 已 superseded → 冲突已自然消解，只记账不动记忆
          双方都活着                        → 只标 conflict 边待复核，不隐藏任何一条

        幂等：只处理 resolution 为空的行；处理完写 resolved_at + resolution，
        status 保持 judged/shadow 原样（不破坏 shadow 的 importance-immune 语义）。
        注意不能用 conditioned on resolved_at 判幂等：LLM 判定脚本在判完时就写了 resolved_at，
        用它做判据会把已判定却没处理的条目永久跳过（首版就这么漏了 2 条）。
        """
        handled = 0
        ts = now_iso()
        rows = self.db.q(
            "SELECT id, new_id, old_id, sim, reason FROM conflict "
            "WHERE verdict='conflict' AND (resolution IS NULL OR resolution='') LIMIT 100"
        )
        for r in rows:
            a = self.db.q1("SELECT id, kind, state, superseded_by FROM memory WHERE id=?", (r["new_id"],))
            b = self.db.q1("SELECT id, kind, state, superseded_by FROM memory WHERE id=?", (r["old_id"],))
            if (not a) or (not b):
                resolution = "one side missing"
            elif a["state"] == "deleted" or b["state"] == "deleted":
                resolution = "one side deleted, already settled"
            elif a["superseded_by"] or b["superseded_by"]:
                resolution = "already superseded"
            else:
                # 双方都活着：标冲突边，留给复核。宁可留着两条，也不误杀。
                self.store._upsert_edge(r["new_id"], r["old_id"], "conflict", 0.6, "llm:conflict-review", ts)
                resolution = "both alive, review edge only"
            self.db.execute(
                "UPDATE conflict SET resolved_at=?, resolved_by='growth:conflict', resolution=? WHERE id=?",
                (ts, resolution, r["id"]),
            )
            handled += 1

        # 兜底：自扫最近条目，抓 LLM 判定还没覆盖到的新增冲突（门槛严格，宁漏不误杀）
        handled += self._resolve_conflicts_scan()

        if handled:
            self.db.commit()
        return handled

    def _resolve_conflicts_scan(self) -> int:
        """自扫兜底：最近 300 条两两比，余弦 ≥0.88 + 同 scope + 实体重合 + 新条目含否定词。
        门槛很严，正常情况命中 0；命中时 jaccard ≥0.5 才真替代，否则只标复核边。
        不单独 commit，由调用方统一提交。"""
        rows = self.db.q(
            "SELECT id, kind, scope, entities, content, embedding, created_at FROM memory "
            "WHERE state IN ('active','cold') AND superseded_by IS NULL AND embedding IS NOT NULL "
            "AND kind NOT IN ('doc','insight') "
            "ORDER BY created_at DESC LIMIT 300"
        )
        if len(rows) < 2:
            return 0
        vecs = np.vstack([np.asarray(unpack(r["embedding"]), dtype=np.float32) for r in rows])
        sims = vecs @ vecs.T
        resolved = 0
        from .text import has_negation

        def entset(r) -> set[str]:
            v = r["entities"]
            try:
                v = json.loads(v) if isinstance(v, str) else v
                return {str(x) for x in (v or []) if str(x).strip()}
            except Exception:
                return set()

        for i in range(len(rows)):
            for j in range(i + 1, len(rows)):
                if sims[i, j] < 0.88:
                    continue
                new, old = rows[i], rows[j]  # rows[i] 较新
                # 只在同一 scope 内判冲突：不同工作区的相似内容不是"新旧版本"
                if new["scope"] != old["scope"]:
                    continue
                inter = entset(new) & entset(old)
                if not inter:
                    continue
                if not (has_negation(new["content"]) and not has_negation(old["content"])):
                    continue
                ts = now_iso()
                union = entset(new) | entset(old)
                jacc = len(inter) / max(1, len(union))
                if jacc >= 0.5:
                    # 强证据：同一主题、实体高度重合、新条目明确否定 → 认定替代，旧条目退出检索
                    self.db.execute(
                        "UPDATE memory SET valid_to=?, superseded_by=? WHERE id=? AND superseded_by IS NULL",
                        (ts, new["id"], old["id"]),
                    )
                    self.store._upsert_edge(new["id"], old["id"], "supersedes", 1.0, "growth:conflict", ts)
                else:
                    # 弱证据：只标一条待复核的冲突边，不隐藏任何一条记忆（防误杀）
                    self.store._upsert_edge(new["id"], old["id"], "conflict", 0.6, "growth:review", ts)
                resolved += 1
        return resolved

    # ------------------------------------------------------------------ 程序性记忆
    def _promote_procedures(self) -> dict[str, Any]:
        """把「被确认有用过的操作规程」提重要度并钉住。

        2026-12-01：返回「为什么没晋升」。原来只回一个 0，日志里长期是「晋升 0 条」，
        分不清是「算完正好不用动」还是「一条都够不到门槛」。实测 procedure 23 条
        的 useful_count **全是 0**，门槛是 ≥2，等于这件机制从来没触发过。

        **故意没有拿 access_count 顶替 useful_count**：库里 13 条 procedure 的
        access_count 已经 ≥10，而 `forgetting.is_immune` 里 `access_count>=8` 本就
        自动免疫（不衰减、不淘汰）。再自动 pin 一遍，额外效果是让它们进检索的
        「重要通道」（`pinned=1 OR importance>=阈值`），会改变排序 —— 那是拿「被深读」
        当「被确认正确」，客户端深读前几条是固定行为，不代表判断对。不动。
        """
        rows = self.db.q(
            "SELECT id, importance, useful_count, pinned FROM memory WHERE kind='procedure' "
            "AND state IN ('active','cold') AND useful_count >= 2"
        )
        n = 0
        for r in rows:
            imp = max(float(r["importance"]), 0.8)
            pin = 1 if int(r["useful_count"]) >= 3 else int(r["pinned"])
            self.db.execute("UPDATE memory SET importance=?, pinned=? WHERE id=?", (imp, pin, r["id"]))
            n += 1
        if n:
            self.db.commit()
        total = self.db.q1(
            "SELECT count(*) AS n FROM memory WHERE kind='procedure' AND state IN ('active','cold')"
        )["n"]
        skipped = ""
        if not n:
            skipped = (
                f"procedure 共 {total} 条，没有一条 useful_count≥2（显式反馈几乎是空的），不动"
                if total else "库里没有 procedure，不动"
            )
        return {"promoted": n, "procedure_total": int(total or 0), "skipped": skipped}

    # ------------------------------------------------------------------ 策略自调
    def _tune_policy(self, apply: bool | None = None) -> dict[str, Any]:
        """按「被反馈命中的比例」微调 kind / source 权重。

        2026-12-01 修两处：

        1. **SQL 只算真判断**。原来是 `COUNT(*)`，把 `verdict='injected'` 也算进
           分母 —— `injected` 是 pipeline 测试写的「这条被注入过」，既不是命中也不是
           落空。库里躺着 4 行，谁跟它们同组谁就被凭空拉低命中率，冤枉着降权。
        2. **返回「为什么没调」，不再只回一个 0**。实测当前任何 kind+source 组最多
           3 条真实反馈（门槛 5），这件机制一直在空转，但日志和 summary 只写「调整 0
           项权重」，读起来像「算完了不用调」，看不出是「根本没料」。自我升级的三件
           里有两件是这种静默空转，必须让它们自己说出来。

        **门槛维持 5 不动**。样本只有两三条时调 kind_weight 是在赌：2026-11 已经吃过
        「insight 类整体降权 0.85，尺子直接掉 2 分」的教训。宁可不动。
        """
        JUDGE = ("useful", "good", "hit", "1", "true",
                 "useless", "bad", "miss", "0", "false")
        ph = ",".join("?" * len(JUDGE))
        rows = self.db.q(
            "SELECT m.kind, m.source, "
            "SUM(CASE WHEN f.verdict IN ('useful','good','hit','1','true') THEN 1 ELSE 0 END) AS hits, "
            "COUNT(*) AS n FROM feedback f JOIN memory m ON m.id=f.memory_id "
            f"WHERE f.verdict IN ({ph}) GROUP BY m.kind, m.source",
            JUDGE,
        )
        updates = 0
        # 2026-12-05（T-1205-102）：默认只出建议、不落权重。
        # 理由：这件机制在真实使用量下几乎不触发；一旦触发就会直接改排序权重，
        # 而 11 月那次「insight 整体降权 0.85」已经证明这类改动会让尺子掉 2 分。
        # 改成「算出来写进 oplog，人看过再决定」，恢复自动应用把 tune_auto_apply 设 true。
        if apply is None:
            apply = bool(self.db.policy().get("tune_auto_apply", False))
        kind_w = dict(self.db.policy().get("kind_weight") or {})
        src_w = dict(self.db.policy().get("source_weight") or {})
        suggested = []
        for r in rows:
            if int(r["n"]) < 5:
                continue
            hit_rate = float(r["hits"]) / float(r["n"])
            delta = 0.15 * (hit_rate - 0.5) * 2  # ±0.15
            new_k = round(max(0.7, min(1.3, float(kind_w.get(r["kind"], 1.0)) + delta)), 3)
            new_s = round(max(0.7, min(1.3, float(src_w.get(r["source"], 1.0)) + delta)), 3)
            suggested.append({"kind": r["kind"], "source": r["source"], "n": int(r["n"]),
                              "hits": int(r["hits"]), "delta": round(delta, 3),
                              "kind_weight": new_k, "source_weight": new_s})
            if apply:
                kind_w[r["kind"]] = new_k
                src_w[r["source"]] = new_s
                updates += 1
        if updates:
            self.db.set_policy("kind_weight", kind_w, note="auto-tuned from feedback")
            self.db.set_policy("source_weight", src_w, note="auto-tuned from feedback")
            self.db.commit()
        elif suggested:
            try:
                self.db.oplog("policy_suggest", "", {"items": suggested, "applied": False},
                              actor="growth")
                self.db.commit()
            except Exception:
                pass
        best = max([int(r["n"]) for r in rows], default=0)
        if updates:
            note = ""
        elif suggested:
            note = f"算出 {len(suggested)} 项调权建议但未应用（tune_auto_apply=false，待人工确认）"
        elif not rows:
            note = "反馈表里一条真判断都没有，权重不动"
        else:
            note = f"最大一组只有 {best} 条真判断，够不到 5 条门槛，权重不动"
        return {"tuned": updates, "suggested": len(suggested), "applied": apply,
                "min_n": 5, "groups": len(rows), "best_n": best, "skipped": note}


def queue_growth_review(db, memory_id: str, theme: str, member_ids, content: str,
                        scope: str, importance: float, extra: dict | None = None) -> str:
    """把自动聚合出的 insight 挂进 inbox 待审（影子审核）。

    只插一行、不改检索：insight 本身已由 remember() 写成 active。
    discard 时才把它置 deleted —— 所以"未审"不会让记忆消失。
    任何异常都吞掉：审核排队失败不能反过来搞挂成长引擎。
    """
    try:
        rid = "rev_" + uuid.uuid4().hex[:16]
        meta = {"memory_id": memory_id, "theme": theme, "members": list(member_ids or []),
                "kind": "growth-review"}
        if extra:
            meta.update(extra)
        body = (content or "")[:2000]
        db.execute(
            "INSERT INTO inbox(id, ts, content, content_hash, scope, source, actor,"
            " gate_score, gate_reason, gate_stage, status, meta)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (rid, now_iso(), body, content_hash(body), scope or "default",
             "growth-review", "growth", float(importance or 0),
             "reflection-pending-review", "reflect", "pending",
             json.dumps(meta, ensure_ascii=False)),
        )
        db.commit()
        return rid
    except Exception:
        logging.getLogger(__name__).warning("growth review queue failed", exc_info=True)
        return ""
