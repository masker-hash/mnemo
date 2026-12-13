"""语义判定与处置（P1：把"堆便签"改成"记忆更新"）。

设计要点
1. 模型调用只做"判定"，不做"处置"；处置是确定性的数据库操作，可审计、可回滚。
2. 调用方看到的是同步语义（写入时就知道结果），但模型调用发生在写锁之外，
   不阻塞其他客户端的读写。
3. 判定超时或失败一律保守：不合并、不切分，记一条待裁决，交由后台补判或人工裁决。
4. 影子模式（settings.merge_shadow=True）只记录判定与理由，不动 memory 行，
   便于先观察判定准确率再开启真实处置。
"""
from __future__ import annotations

import json
import logging
import re
import socket
import time
import urllib.request
import uuid
from typing import Any

from .db import now_iso
from .embed import pack
from .text import content_hash, normalize

# ---- C3 规则兜底（c3-rule-precheck-20261127）：judge 超时也要留下能看懂的初判 ----
import difflib

# 2026-11-30：去掉 份/条/台/个/次/岁 这些口语量词。
# 实锤案例：cfl_d49adda1835c4005 把「135 个人」和「1/17/18」判成事实冲突（rule:conflict|个 135 <-> 1/17/18），
# 而两条讲的根本是不同时间的两件事（11-28 装 EGO 浏览器 / 11-15 装 dsh-ego-browser 插件）。
# 量词只数个数，不构成"事实对不上"。真事实是尺寸、重量、容量、速率、价格、时长、端口、IP。
_UNIT_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(GB|MB|TB|KB|GHz|MHz|Mbps|ms|kg|cm|mm|%|元|块|天|小时|分钟)",
    re.I)
_IP_RE = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")


def _num_facts(text):
    """把文本里的"数字+单位"和 IP 抽成可对比的事实集合。"""
    t = normalize(text or "")
    facts = {}
    for m in _IP_RE.finditer(t):
        facts.setdefault("ip", set()).add(m.group(0))
    for m in _UNIT_RE.finditer(t):
        facts.setdefault(m.group(2).lower(), set()).add(m.group(1))
    return facts


_TD_RE = re.compile(r"\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?|\d{1,2}:\d{2}(?::\d{2})?|\d{1,2}月\d{1,2}日")


def _bare_nums(t):
    """去掉时间/日期形态后剩下的数字（端口、版本、数量这类真事实）。"""
    t = _TD_RE.sub(" ", t or "")
    return set(re.findall(r"\d{2,}(?:\.\d+)?", t))


def rule_precheck(old_text, new_text, policy=None):
    """确定性初判（c3-rule-v2-20261127）：只给结论和证据，不动数据。拿不准返回 None。

    顺序有讲究：先看文字像不像，再看数字对不对。
    - 几乎同一句话但数字变了（端口 7788→7789 这种）→ conflict，不能当重复
    - 文字高度一致 → duplicate
    - 只是同主题、数字有冲突 → conflict
    - 同主题、无冲突 → complement

    2026-11-29：三个阈值改走 policy（sim.rule_conflict / sim.rule_duplicate /
    sim.rule_complement），查不到就用原来的硬编码值。以前只能改代码，改完还得重启。
    """
    p = policy or {}
    try:
        t_conf = float(p.get("sim.rule_conflict") or 0.90)
        t_dup = float(p.get("sim.rule_duplicate") or 0.92)
        t_comp = float(p.get("sim.rule_complement") or 0.60)
    except (TypeError, ValueError):
        t_conf, t_dup, t_comp = 0.90, 0.92, 0.60
    try:
        ra, rb = normalize(old_text or "")[:600], normalize(new_text or "")[:600]
        if not ra or not rb:
            return None
        ratio = difflib.SequenceMatcher(None, ra, rb).ratio()
        a, b = _num_facts(old_text), _num_facts(new_text)
        clashes = []
        for unit in sorted(set(a) & set(b)):
            va, vb = a.get(unit) or set(), b.get(unit) or set()
            if va and vb and not (va & vb):
                clashes.append("%s %s <-> %s" % (unit, "/".join(sorted(va)), "/".join(sorted(vb))))
        na, nb = _bare_nums(ra), _bare_nums(rb)
        if ratio >= t_conf and (na != nb):
            return {"verdict": "conflict", "rule": "num-near",
                    "evidence": "几乎同一句话但数字不一样 %s <-> %s" % (
                        "/".join(sorted(na)[:3]) or "-", "/".join(sorted(nb)[:3]) or "-")}
        if ratio >= t_dup:
            return {"verdict": "duplicate", "rule": "sim", "evidence": "文字几乎一样 %.2f" % ratio}
        # 2026-11-30：数字对不上只在"本来就同主题"时才算冲突。
        # 两条讲不同事情、恰好都出现数字，太正常了，不能因此判冲突。
        if clashes and ratio >= t_comp:
            return {"verdict": "conflict", "rule": "num", "evidence": "；".join(clashes[:3])}
        if ratio >= t_comp:
            return {"verdict": "complement", "rule": "sim", "evidence": "同主题不同细节 %.2f" % ratio}
        return None
    except Exception:
        return None


log = logging.getLogger("mnemo.judge")

_SYSTEM = "你是记忆库的关系判定器，只输出 JSON，不输出任何解释文字。"

# 0.6.53 提示词改口径：原来末尾写「各自单独看都完整就选 unrelated，宁可 unrelated」，
# 实测把 complement 压到 0/5——同一对象的两个侧面全被判成无关，「互补两条能不能合并」等于关死。
# 改成主语口径（先判主语是否同一对象，再判四种关系）后：判官回归 complement 5/5、总 20/20（三次投票取多数），
# 冲突 5/5、无关 5/5 都没塌。实验台 _pclab\tools\judge_prompt_lab.py，明细 _pclab\judge-lab。
_PROMPT = """A（已有记忆）：
{old}

B（新写入记忆）：
{new}

只回答一个问题：这两条该不该并成一条？只输出 JSON：
{{"verdict":"duplicate|complement|conflict|unrelated","reason":"不超过20字"}}

判定分两步，先判主语、再判关系。

第一步 主语是不是同一个对象（同一款软件、同一项服务、同一个人的同一项指标、同一部作品、同一台设备）：
- 主语不同 → 只选 unrelated，哪怕它们同属一个大项目、同一类工具、装在同一块盘上。
- 主语相同 → 只可能在 duplicate / complement / conflict 里选，不许选 unrelated。

第二步 主语相同时再分：
- duplicate：两边说的是同一件事实，合并后不丢信息。换词、精简、加时间戳、补上名字都算同一件事。
- conflict：同一对象的数值、时间、结论、状态互相矛盾（端口 7788 对 7789、版本号不一致、旧结论被推翻）。
- complement：同一对象的两个不同侧面，各自只讲了一半——一个说装在哪、一个说怎么访问；一个说进度、一个说目标。合成一条才完整。
"""

# 文档类永不合并、永不切分（避免把长文档搅在一起）
NO_MERGE_KINDS = ("doc",)


def llm_verdict(settings, old_text: str, new_text: str, policy: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """调一次模型判定；任何异常都返回 None（保守）。

    2026-11-28 拆原因码：不判的原因写进 settings 上的 _last_judge_fail，供 handle() 记 oplog
    时区分 timeout / low_conf / error / not_configured。原来全意进 judge_unknown，超时和
    真判不出混在一起，出问题查不出来（交接书 8.3）。

    2026-12-01：模型可由 policy.judge.model 覆盖。实测免费池在凌晨批量判官时段被打满、
    12 次返回 None（judge-timeout-or-error），换成固定后端的付费小模型才稳。
    """
    url = (settings.llm_url or "").rstrip("/")
    pol = policy or {}
    model = str(pol.get("judge.model") or "").strip() or settings.llm_model
    if not url or not model:
        setattr(settings, "_last_judge_fail", "not_configured")
        return None
    payload = {
        "model": model,
        "temperature": 0,
        "max_tokens": 120,
        "messages": [
            {"role": "system", "content": _SYSTEM},
            {"role": "user", "content": _PROMPT.format(old=old_text[:600], new=new_text[:600])},
        ],
    }
    req = urllib.request.Request(
        url + "/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {settings.llm_key}" if settings.llm_key else "",
        },
        method="POST",
    )
    # 2026-12-01：超时也改为可配（policy.judge.timeout_ms），与环境变量同因由 ——
    # 容器环境变量创建时固定，改不了。实测换到固定后端后中位 3.0 秒，但 11 条重判里
    # 仍有 1 条跑到 12.01 秒被 12 秒的旧上限掐掉，说明上限卡得太紧：判官是在"要写新条
    # 且撞上高相似旧条"时才跑一次，多等几秒不会拖慢正常写入，超时反而会留下 unknown。
    try:
        timeout_ms = int(pol.get("judge.timeout_ms") or 0) or int(settings.judge_timeout_ms)
    except Exception:
        timeout_ms = int(settings.judge_timeout_ms)
    timeout = max(0.3, timeout_ms / 1000.0)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8", "replace"))
        text = (body.get("choices") or [{}])[0].get("message", {}).get("content", "") or ""
        m = re.search(r"\{.*\}", text, re.S)
        obj = json.loads(m.group(0)) if m else {}
        verdict = str(obj.get("verdict", "")).strip().lower()
        if verdict not in ("duplicate", "complement", "conflict", "unrelated"):
            setattr(settings, "_last_judge_fail", "low_conf")
            return None
        return {"verdict": verdict, "reason": str(obj.get("reason", ""))[:60]}
    except (socket.timeout, TimeoutError) as exc:
        setattr(settings, "_last_judge_fail", "timeout")
        log.info("judge timeout (%s)", exc)
        return None
    except Exception as exc:  # 网络/解析失败都保守
        setattr(settings, "_last_judge_fail", "error")
        log.info("judge skipped (%s)", exc)
        return None


def _join_content(old: str, new: str) -> str:
    """互补合并：短的一方若已被长的一方包含，则保留长的；否则按行拼接去重。"""
    a, b = old.strip(), new.strip()
    if a in b:
        return b
    if b in a:
        return a
    lines = [x.strip() for x in (a + "\n" + b).splitlines() if x.strip()]
    uniq: list[str] = []
    for line in lines:
        if line not in uniq:
            uniq.append(line)
    return "\n".join(uniq)


class Judge:
    """把"判定结果"落成数据库变更。调用方保证在 store 锁内执行。"""

    def __init__(self, store):
        self.store = store
        self.db = store.db
        self.s = store.s

    # ---------------------------------------------------------------- 记录
    def _record(self, *, kind: str, scope: str, new_id: str, old_id: str,
                verdict: str, sim: float, reason: str, status: str, detail: dict | None = None) -> str:
        cid = "cfl_" + uuid.uuid4().hex[:16]
        self.db.execute(
            "INSERT INTO conflict(id, ts, kind, scope, new_id, old_id, verdict, sim, reason, status, detail) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (cid, now_iso(), kind, scope, new_id, old_id, verdict, float(sim), reason,
             status, json.dumps(detail or {}, ensure_ascii=False)),
        )
        return cid

    # ---------------------------------------------------------------- 护栏
    def _guard(self, old_row, new_row) -> str:
        """返回拦截原因（空串表示放行）。"""
        if old_row["kind"] in NO_MERGE_KINDS or new_row["kind"] in NO_MERGE_KINDS:
            return "doc-kind"
        if int(old_row["pinned"] or 0) or int(new_row["pinned"] or 0):
            return "pinned"
        immunity = float(self.s.immunity_importance)
        if float(old_row["importance"]) >= immunity or float(new_row["importance"]) >= immunity:
            return "importance-immune"
        # 合并冷却：同一条记忆 24 小时内只允许处置一次
        cd_key = f"merge_cd:{old_row['id']}"
        last = self.db.get_meta(cd_key)
        if last:
            try:
                age = time.time() - float(last)
            except ValueError:
                age = 1e9
            if age < self.s.merge_cooldown_hours * 3600:
                return "cooldown"
        return ""

    def _touch_cooldown(self, mid: str) -> None:
        self.db.set_meta(f"merge_cd:{mid}", str(time.time()))

    # ---------------------------------------------------------------- 处置
    def handle(self, new_id: str, old_id: str, sim: float, verdict: dict[str, Any] | None) -> dict[str, Any]:
        old_row = self.db.q1("SELECT * FROM memory WHERE id=?", (old_id,))
        new_row = self.db.q1("SELECT * FROM memory WHERE id=?", (new_id,))
        if not old_row or not new_row:
            return {"action": "skip", "reason": "missing-row"}

        if verdict is None:
            # c3-rule-precheck-20261127：模型没答上来，先用规则扫一遍留下初判，人复核时不用从零看
            # fix-20261128：判官超时/失败不再一律塞 pending。规则也不认为是冲突的，标 skipped 留痕但不进
            #   待审池——否则「不同设备、不同路径」这类无关条目会把池子灌满（库里 49+ 条同款都靠人工清）。
            try:
                _pol = self.db.policy()
            except Exception:
                _pol = {}
            pre = rule_precheck(old_row["content"], new_row["content"], _pol)
            reason = "judge-timeout-or-error"
            if pre:
                reason = "rule:%s|%s" % (pre.get("verdict"), (pre.get("evidence") or "")[:40])
            pre_verdict = (pre or {}).get("verdict") or "unknown"
            status = "pending" if pre_verdict == "conflict" else "skipped"
            cid = self._record(kind=new_row["kind"], scope=new_row["scope"], new_id=new_id, old_id=old_id,
                               verdict=pre_verdict, sim=sim,
                               reason=reason, status=status,
                               detail=({"precheck": pre} if pre else None))
            self.db.oplog("judge_unknown", new_id,
                          {"old": old_id, "sim": round(sim, 4), "conflict": cid,
                           "precheck": (pre or {}).get("verdict"), "status": status,
                           "why": getattr(self.s, "_last_judge_fail", None) or "unknown"}, actor="judge")
            self.db.commit()
            return {"action": status, "conflict_id": cid, "precheck": pre}

        v = verdict["verdict"]
        reason = verdict.get("reason", "")

        # 2026-11-29：判官新增无关出口。无关意味着既不合并也不建边，只留 oplog 痕迹；
        # 不写 conflict 表——那张表的语义是「待处置冲突」，写进来会把待审池灌满。
        # 放在影子模式之前，这样影子期也能干净地统计「本该判无关」的比例。
        if v == "unrelated":
            self.db.oplog("judge_unrelated", new_id,
                          {"old": old_id, "sim": round(sim, 4), "reason": reason}, actor="judge")
            self.db.commit()
            return {"action": "unrelated"}

        # 影子模式：只记账，不动数据
        if self.s.merge_shadow:
            cid = self._record(kind=new_row["kind"], scope=new_row["scope"], new_id=new_id, old_id=old_id,
                               verdict=v, sim=sim, reason=reason, status="shadow",
                               detail={"shadow": True, "guard": self._guard(old_row, new_row)})
            self.db.oplog("judge_shadow", new_id, {"old": old_id, "verdict": v, "sim": round(sim, 4)}, actor="judge")
            self.db.commit()
            return {"action": "shadow", "verdict": v, "conflict_id": cid}

        guard = self._guard(old_row, new_row)
        if guard:
            # 2026-12-04：把「等冷却」和「要人定夺」拆开。
            # cooldown 只是时间没到，不是分歧；记成 pending 会让待审池无界增长
            # （12-04 实测涨到 190 条，recall 每次白带一句告警，其中 169 条的对象早已不在库），
            # 而且没有任何任务回头消费它。现在记 deferred，由 flush_deferred() 到期收尾。
            # doc-kind / pinned / importance-immune 是真的要人看，仍走 pending。
            _st = "deferred" if guard == "cooldown" else "pending"
            cid = self._record(kind=new_row["kind"], scope=new_row["scope"], new_id=new_id, old_id=old_id,
                               verdict=v, sim=sim, reason=reason, status=_st,
                               detail={"guard": guard})
            self.db.oplog("judge_guarded", new_id, {"old": old_id, "verdict": v, "guard": guard}, actor="judge")
            self.db.commit()
            return {"action": "guarded", "verdict": v, "guard": guard, "conflict_id": cid}

        if v == "conflict":
            return self._split(old_row, new_row, sim, reason)
        if v == "complement":
            return self._merge(old_row, new_row, sim, reason)

        # duplicate：直接指向旧条，避免重复副本
        cid = self._record(kind=new_row["kind"], scope=new_row["scope"], new_id=new_id, old_id=old_id,
                           verdict="duplicate", sim=sim, reason=reason, status="resolved",
                           detail={"action": "duplicate"})
        self.db.execute(
            "UPDATE memory SET state='archived', consolidated_into=?, superseded_by=? WHERE id=?",
            (old_id, old_id, new_id),
        )
        self._touch_cooldown(old_id)
        self.db.oplog("judge_duplicate", new_id, {"old": old_id, "sim": round(sim, 4)}, actor="judge")
        self.db.commit()
        return {"action": "duplicate", "reused": old_id, "conflict_id": cid}

    def _close(self, cid: str, status: str, resolution: str) -> None:
        self.db.execute(
            "UPDATE conflict SET status=?, resolved_at=?, resolved_by=?, resolution=? WHERE id=?",
            (status, now_iso(), "judge-auto", resolution, cid),
        )

    def flush_deferred(self, limit: int = 40) -> dict[str, Any]:
        """冷却期挂起的重复条到期后自动收尾（2026-12-04，CONFIG-LOCK 第 107 节）。

        起因：handle() 里 merge 冷却（同一条 24h 内只处置一次）原本把 duplicate 也记成 pending，
        但没有任何任务回头消费，待审池一路涨到 190 条，recall 每次白带一句「有 N 条冲突待裁决」，
        而那 190 条里 169 条的对象早就不在库了。语义上它不是「冲突」，是「等冷却结束再合并」。

        处置口径：
        - 对象任一不 active → 结案 skipped（别的路径已经处理过，这条待办没意义）
        - 仍在冷却期内 → 留到下轮
        - verdict=duplicate 且对象都在 → 自动归并，结案 resolved
        - verdict=complement/conflict → 降级回 pending 交给人看（自动合并/切分风险大，不自作主张）
        """
        cd = float(self.s.merge_cooldown_hours) * 3600
        now = time.time()
        rows = self.db.q(
            "SELECT id, new_id, old_id, verdict, sim, reason FROM conflict "
            "WHERE status='deferred' ORDER BY ts LIMIT ?", (limit,))
        stat = {"scanned": len(rows), "merged": 0, "closed": 0, "waiting": 0,
                "to_manual": 0, "error": 0}
        for r in rows:
            cid, nid, oid = r["id"], r["new_id"], r["old_id"]
            new_row = self.db.q1("SELECT id, state FROM memory WHERE id=?", (nid,))
            old_row = self.db.q1("SELECT id, state FROM memory WHERE id=?", (oid,))
            if (not new_row or not old_row
                    or new_row["state"] != "active" or old_row["state"] != "active"):
                self._close(cid, "skipped", "对象已不 active（已被别的路径合并/归档），本条无需处置")
                stat["closed"] += 1
                continue
            last = self.db.get_meta(f"merge_cd:{oid}")
            if last:
                try:
                    if now - float(last) < cd:
                        stat["waiting"] += 1
                        continue
                except ValueError:
                    pass
            try:
                if r["verdict"] == "duplicate":
                    self.db.execute(
                        "UPDATE memory SET state='archived', consolidated_into=?, superseded_by=? WHERE id=?",
                        (oid, oid, nid))
                    self._touch_cooldown(oid)
                    self._close(cid, "resolved", "冷却到期，自动归并为重复条")
                    self.db.oplog("judge_deferred_merged", nid,
                                  {"old": oid, "sim": round(float(r["sim"]), 4)}, actor="judge")
                    stat["merged"] += 1
                else:
                    self.db.execute(
                        "UPDATE conflict SET status='pending', reason=? WHERE id=?",
                        ((r["reason"] or "") + "｜冷却到期，非重复类，需人工定夺", cid))
                    stat["to_manual"] += 1
            except Exception:
                log.warning("flush deferred failed: %s", cid, exc_info=True)
                stat["error"] += 1
        self.db.commit()
        return stat

    def _merge(self, old_row, new_row, sim: float, reason: str) -> dict[str, Any]:
        merged = _join_content(old_row["content"], new_row["content"])
        tags = sorted(set(json.loads(old_row["tags"] or "[]")) | set(json.loads(new_row["tags"] or "[]")))
        imp = max(float(old_row["importance"]), float(new_row["importance"]))
        meta = json.loads(old_row["meta"] or "{}")
        hist = meta.setdefault("history", [])
        hist.append({
            "ts": now_iso(),
            "content": old_row["content"][:2000],
            "source": old_row["source"],
            "importance": old_row["importance"],
        })
        meta["history"] = hist[-5:]
        meta["contributors"] = sorted(set(meta.get("contributors", [])) | {old_row["source"], new_row["source"]})
        # 2026-11-27（C04b）：判官合并后仍用原话算相似度 / 建索引。新写入的原话优先，
        # 否则合并一次就把材料退回改写稿。只影响向量与 fts，content / content_norm 不动。
        try:
            _nmeta = json.loads(new_row["meta"] or "{}")
            _nraw = _nmeta.get("raw") if isinstance(_nmeta, dict) else None
            if isinstance(_nraw, str) and _nraw.strip():
                meta["raw"] = _nraw.strip()
        except Exception:
            pass
        sim_text, sim_norm = self.store._sim_material(merged, meta)
        vec = self.store.embedder.encode_one(sim_text, is_query=False)
        self.db.execute(
            "UPDATE memory SET content=?, content_norm=?, content_hash=?, tags=?, importance=?, embedding=?, "
            "embed_model=?, meta=?, revision=revision+1, updated_at=?, retention=1.0, "
            "valid_from=COALESCE(valid_from, ?) WHERE id=?",
            (merged, normalize(merged), content_hash(merged), json.dumps(tags, ensure_ascii=False),
             imp, pack(vec), self.store.embedder.name, json.dumps(meta, ensure_ascii=False),
             now_iso(), old_row["valid_from"] or old_row["created_at"], old_row["id"]),
        )
        self.store._index_fts(self.store._rowid(old_row["id"]), sim_norm)
        self.db.vec_delete(old_row["id"])
        self.db.vec_upsert(old_row["id"], pack(vec))
        self.db.execute(
            "UPDATE memory SET state='consolidated', consolidated_into=? WHERE id=?",
            (old_row["id"], new_row["id"]),
        )
        cid = self._record(kind=old_row["kind"], scope=old_row["scope"], new_id=new_row["id"],
                           old_id=old_row["id"], verdict="complement", sim=sim, reason=reason,
                           status="resolved", detail={"action": "merge", "merged_chars": len(merged)})
        self._touch_cooldown(old_row["id"])
        self.db.oplog("judge_merge", old_row["id"], {"from": new_row["id"], "sim": round(sim, 4)}, actor="judge")
        self.db.commit()
        self.store._vec_dirty = True
        return {"action": "merged", "into": old_row["id"], "conflict_id": cid}

    def _split(self, old_row, new_row, sim: float, reason: str) -> dict[str, Any]:
        ts = now_iso()
        self.db.execute(
            "UPDATE memory SET state='superseded', valid_to=?, superseded_by=?, updated_at=? WHERE id=?",
            (ts, new_row["id"], ts, old_row["id"]),
        )
        self.db.execute("UPDATE memory SET valid_from=COALESCE(valid_from, ?) WHERE id=?", (ts, new_row["id"]))
        self.store._upsert_edge(new_row["id"], old_row["id"], "supersedes", max(0.6, sim), reason[:80], ts)
        cid = self._record(kind=new_row["kind"], scope=new_row["scope"], new_id=new_row["id"],
                           old_id=old_row["id"], verdict="conflict", sim=sim, reason=reason,
                           status="pending", detail={"action": "split", "valid_to": ts})
        self._touch_cooldown(old_row["id"])
        self.db.oplog("judge_split", new_row["id"], {"old": old_row["id"], "sim": round(sim, 4)}, actor="judge")
        self.db.commit()
        return {"action": "split", "superseded": old_row["id"], "conflict_id": cid}
