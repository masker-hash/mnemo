# -*- coding: utf-8 -*-
"""主题条提炼（S11）：把"流水账里的一句话"提炼成一条可检索的 fact。

为什么：S10 手工补 Q79 证明了"主题条值钱"，但一条条手写不可持续。
这里做成只提炼**能逐字核对**的事实：LLM 只负责挑句子，**必须回引原文片段**，
落库前用 `quote in 原文` 硬校验，校验不过直接丢。宁可漏，不许编。

开关：policy.distill.enabled（默认 0，先在观察期手动跑）。
"""
from __future__ import annotations

import json
import logging
import re
import urllib.request
from typing import Any

log = logging.getLogger("mnemo.distill")

# 候选只取"人说的话"：日记/事件/自由记录。技术文档和外部笔记不参与（那是 doc_chunk/ext 的活）。
# 2026-12-11（S18）：把 imprint 也挡在门外。理由是实测：近 3 天 26 条候选里 15 条是
# 「印象·某某」的人像观察卡，模型从它们身上提炼出来的全是「常被问 X」「喜欢被叫 Y」
# 这类**关于角色本身的元描述**——那不是"以后会被再问到的事实"，落库就是往里灌回声。
SKIP_SRC = ("edgeever", "gallery-index", "mnemon-doc", "doc_section", "index-ledger", "imprint")
PROMPT = (
    "你是记忆库的提炼模块。下面是一段主人的日记/事件记录。请从中挑出**最多 2 条**"
    "『以后会被再次问到的事实』（例如：定了哪家店、某个决定、某个结论、某个偏好）。\n"
    "硬规则：\n"
    "1) 每条必须给 `quote`：从原文里**逐字复制**的一段（8~40 字），不许改写、不许拼接；\n"
    "2) `title` ≤24 字，用问话里会出现的词（如「团建聚餐定了X」）；\n"
    "3) `kind` 只能取 fact / decision / preference；\n"
    "4) 原文里没有明确说的事，宁可不给。\n"
    "5) **必须与具体的事物绑定**：地点、价格、日期、型号、数量、某条决定或某个结论。\n"
    "6) **不许提炼「关于角色本身的描述」**——「常被问什么」「喜欢被怎么称呼」"
    "「ta 是个什么样的人」这类一律不给，那不是事实，是印象。\n"
    '只输出 JSON：{"facts":[{"quote":"…","title":"…","kind":"fact"}]}\n\n原文：\n'
)


class Distiller:
    def __init__(self, store):
        self.store = store
        self.db = store.db
        self.s = store.s
        self._dead = False
        self._so = None

    # ---------------------------------------------------------------- 语义查重
    def _dup(self, text: str, scope: str) -> bool:
        """写库前的语义查重：库里已有同 scope 的条目、向量相似 ≥0.88，就不落。

        为什么：2026-12-10 首轮常开实测，三条产出全是对规矩条的二次改写
        （「记忆库命令用 mnemo_mcp.ps1」「新会话先跑开场查记忆」「比分数只认同库同题同机」），
        与源条语义几乎同义。库里多一条同义条不是"更聪明"，是让检索多一个竞争者。
        """
        if self._so is None:
            # MemoryStore 继承 SearchMixin（search_ops.py），检索能力就在 store 自己身上
            self._so = self.store
        try:
            r = self._so.search(text, k=3, scope=scope, kinds=["fact", "decision", "preference"],
                                include_archived=False, touch=False, trace=False, explain=False)
        except Exception as exc:
            log.warning("distill dedupe search failed: %s", exc)
            return False
        top = (r.get("results") or [None])[0]
        if not top:
            return False
        try:
            return float(top.get("sim") or 0.0) >= 0.88
        except Exception:
            return False

    # ---------------------------------------------------------------- LLM
    def _ask(self, text: str) -> list[dict[str, Any]]:
        if not (self.s.llm_url and self.s.llm_model) or self._dead:
            return []
        url = self.s.llm_url.rstrip("/")
        if not url.endswith("/chat/completions"):
            url += "/chat/completions"
        body = json.dumps({
            "model": self.s.llm_model,
            "messages": [{"role": "user", "content": PROMPT + text[:1200]}],
            "temperature": 0.1,
            "max_tokens": 500,
        }).encode("utf-8")
        req = urllib.request.Request(url, data=body, method="POST")
        req.add_header("Content-Type", "application/json")
        if self.s.llm_key:
            req.add_header("Authorization", "Bearer " + self.s.llm_key)
        try:
            with urllib.request.urlopen(req, timeout=45) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            raw = (data["choices"][0]["message"]["content"] or "").strip()
        except Exception as exc:
            log.warning("distill llm failed: %s", exc)
            self._dead = True
            return []
        m = re.search(r"\{.*\}", raw, re.S)
        if not m:
            return []
        try:
            obj = json.loads(m.group(0))
        except Exception:
            return []
        return obj.get("facts") or []

    # ---------------------------------------------------------------- 主流程
    def run(self, limit: int = 3, dry: bool = False) -> dict[str, Any]:
        self._dead = False
        pol = self.db.policy()
        if not int(pol.get("distill.enabled", 0) or 0):
            return {"skipped": "disabled"}
        min_c = int(pol.get("distill.min_chars", 60) or 60)
        max_c = int(pol.get("distill.max_chars", 1500) or 1500)
        days = int(pol.get("distill.lookback_days", 3) or 3)
        rows = self.db.q(
            "SELECT id, kind, scope, source, title, content, meta FROM memory "
            "WHERE state='active' AND kind IN ('event','note','insight','rule') "
            "AND length(content) BETWEEN ? AND ? "
            "AND created_at >= datetime('now', ?) "
            "ORDER BY created_at DESC LIMIT ?",
            (min_c, max_c, "-%d days" % days, limit * 6))
        made, seen, skipped = 0, 0, 0
        out: list[dict[str, Any]] = []
        for r in rows:
            if made >= limit:
                break
            meta = r["meta"] or ""
            if '"distill_done"' in meta or r["source"] in SKIP_SRC:
                continue
            seen += 1
            facts = self._ask(r["content"] or "")
            wrote = 0
            # 2026-12-11（S18）：每条源最多落 1 条。理由：原来是 2 条，同一段日记会被
            # 拆成「两个半句」两条落库，互相挤占名额；主题条的价值在"一条顶一条"，
            # 不在数量。宁可少，不许稀。
            for f in facts[:1]:
                quote = str(f.get("quote") or "").strip()
                title = str(f.get("title") or "").strip()[:40]
                kind = str(f.get("kind") or "fact")
                if kind not in ("fact", "decision", "preference"):
                    kind = "fact"
                # 硬校验：原文里真有这段字，才允许落库
                if not quote or len(quote) < 6 or quote not in (r["content"] or ""):
                    skipped += 1
                    continue
                if not title or self.db.q1("SELECT 1 FROM memory WHERE title=? AND state='active'", (title,)):
                    skipped += 1
                    continue
                # 2026-12-10：信息增益闸。实测「提炼」出来的 quote 往往就是短源条的整段，
                # 落库等于把原条切一刀再存一遍。quote 占原文过半就直接不提炼。
                if len(quote) > 0.55 * max(len(r["content"] or ""), 1):
                    skipped += 1
                    continue
                body = "【提炼】%s\n原文：%s\n出处：%s（%s）" % (quote, quote, r["title"], r["id"])
                # 2026-12-10：owner 区只放"人和家当"，提炼出来的操作规矩不许继承过去
                # （owner 不衰减、不降冷、API 删除还会被 protected-scope 拦住）。
                scope_out = "ops" if str(r["scope"] or "") == "owner" else r["scope"]
                if not dry and self._dup(quote, scope_out):
                    skipped += 1
                    continue
                out.append({"from": r["id"], "title": title, "kind": kind, "quote": quote})
                if not dry:
                    # 2026-12-10（S-1210）：tags 原来写成字符串 "distill,topic"，
                    # 而写口是按可迭代对象逐个 str() 取值的——字符串被逐字符拆开，
                    # 库里落成 ["d","i","s","t","i","l","l",",","t","o","p","i","c"]。
                    # 实测：全部 mnemo-distill 来源的条都带着这种字符标签（12-10 深夜发现）。
                    self.store.remember(body, kind=kind, scope=scope_out, title=title,
                                        tags=["distill", "topic"], source="mnemo-distill",
                                        actor="mnemo-distill", importance=0.5,
                                        # T7：distill 这条链上原话（quote）和源记忆 id 本来就有，
                                        # 以前只塞进 meta，检索侧和审计侧都读不到列。
                                        quote=quote, source_ids=[r["id"]],
                                        meta={"distill_from": r["id"], "client": "mnemo-distill",
                                              "quote": quote})
                    wrote += 1
            if not dry and wrote:
                try:
                    m = json.loads(meta or "{}")
                except Exception:
                    m = {}
                m["distill_done"] = 1
                # 2026-12-11（S16）：原来走 db.q() 写库，被只读连接接走静默失败（PF-49）。改写口。
                self.db.execute("UPDATE memory SET meta=? WHERE id=?", (json.dumps(m, ensure_ascii=False), r["id"]))
                self.db.commit()
            made += wrote
        return {"seen": seen, "made": made, "skipped": skipped, "facts": out[:10], "dry": dry}
