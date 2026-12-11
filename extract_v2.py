# -*- coding: utf-8 -*-
"""两段式抽取 v2：先只抽不判，再判 ADD/UPDATE/DELETE/NOOP，产物只落 extract_candidate。

为什么要有这个模块（2026-12-11 实测）：
线上抽取 `profile.extract` 切到 on 之后 13 次调用 12 次返回空、只有 1 条落库。
12-11 晚在 12 个真实会话上做了一次对照预演，只改**输入形状**（会话摘要 + 最近 10 轮，
照 Mem0 的做法），同一个模型、同一份豆包端点，结果从 0.08 条/会话变成 **10.8 条/会话**。
所以"抽不出来"不是模型不行，是喂错了东西 —— 单条记忆正文里本来就没有自足的事实。

设计约束（都是踩过的坑）：
- 两段必须分开。第一段只抽，任何"值不值得记"的判断都会让模型倾向输出空数组。
- 闸门改成打分（future_utility / novelty / factual 各 0-1），低于阈值进 dropped 而不是丢弃，
  这样还能回头看漏了什么。**safe 仍然一票否决**（凭据绝不入库）。
- 产物只写 extract_candidate，不碰 memory。人工看过精度才允许 promote。
- 每条候选必须带 quote（≤120 字原文片段），否则宁可不要这条 —— 没有 provenance 的事实
  无法审计，也就无法纠错。

用法：
    python -m mnemo.extract_v2 --sessions 5            # 跑最近 5 个会话，落影子表
    python -m mnemo.extract_v2 --sessions 5 --dry      # 只打印，不写库
    python -m mnemo.extract_v2 --session <session_id>  # 指定会话
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
import urllib.request
import uuid
from typing import Any

log = logging.getLogger("mnemo.extract_v2")

# ---------------------------------------------------------------- 第一段：只抽

STAGE1_PROMPT = """你是记忆抽取器。下面是一段真实会话（含机器拼的摘要与最近若干轮）。
任务：只做**抽取**，不做任何"值不值得记"的判断，也不要写"无"。
抽出的候选事实要写成一句**自足**的陈述（脱离对话也能看懂，主语写清楚），并严格遵守：
1. 只抽原文明确写出的信息；不推断、不补全、不总结。
2. 每条候选必须给 verbatim：原文里连续的一段话（≤120 字），从里面能读出这条事实。
3. 删掉寒暄、重复、纯命令（"继续"）、纯情绪。
4. 事实有多条就输出多条；同一件事的多个属性拆成多条。
5. kind 只能取：fact / preference / decision / event / profile / rule。
6. confidence 0-1，表示"原文是否明确支持这条"。

只输出 JSON 数组，不要解释：
[{"text":"...","kind":"fact","confidence":0.9,"verbatim":"...","turn_ids":[3,4]}]
没有可抽的就输出 []。"""

# ---------------------------------------------------------------- 第二段：判

STAGE2_PROMPT = """你在维护一个长期记忆库。下面是「新候选事实」和「库中已有的相似记忆」。
对每条候选，从四个动作里选一个：
- ADD：库里没有这件事，新增。
- UPDATE：库里那条讲的是同一件事但内容已过时/更粗，用新的替换它（给出 target 编号）。
- DELETE：库里那条是错的，应当作废（给出 target 编号）。
- NOOP：同义改写、信息量没有增加，或候选本身不值得入长期记忆。

判据：
1. material difference：只有信息真的变了（数值、状态、结论）才算 UPDATE；换个说法不算。
2. 一次性流水（"今天跑了 3 次测试"）、过程性汇报（"已经改好了"）→ NOOP。
3. 与本会话无关的闲聊 → NOOP。

**最容易判错的一条，务必按它来**：相似记忆只说明"话题撞了"，不等于"这事已经记过"。
只要候选带来了库里没有的**新信息**（一个数值、一个路径、一个结论、一个决定），
哪怕相似度 0.7 以上，也要 ADD（若与某条讲的是同一件事且更新，则 UPDATE）。
反过来，只有"同一件事、同一精度、只是换了说法"才 NOOP。
拿不准时选 ADD —— 后面还有人工核，漏记比多记更难补。

只输出 JSON 数组，每条对应一个候选，不要解释：
[{"idx":0,"action":"ADD","target":"","reason":"..."}]
target 只在 UPDATE / DELETE 时填，且必须**原样抄**「相似记忆」里给出的 id（mem_ 开头那一整串，
不许截断、不许改写）。没有合适的 target 就别选 UPDATE/DELETE。"""

ACTIONS = ("ADD", "UPDATE", "DELETE", "NOOP")

# 近重复闸门：与库中某条相似度到这个程度，ADD 一律降 NOOP（理由写进 gate_json.near_dup）
NEAR_DUP_SIM = 0.80

# safe 闸门：任何看起来像凭据的串一律拒。宁可误杀。
# 2026-12-11（T27）：补两类实测漏网 ——
#   ① UUID 形状的密钥（模型把魔搭 key 抽成 "ms-979f41da-9b24-4f6a-897a-707b86031de8"）
#   ② 带前缀的 API key（ms-/pk-/rk-/ak-… + 16 位以上）
# 这两类都是"看起来像标识符"的凭据，只靠 32 位连续 hex 抓不到。
_CRED = re.compile(
    r"(sk-[A-Za-z0-9]{16,}|ghp_[A-Za-z0-9]{20,}|xox[baprs]-[A-Za-z0-9-]{10,}"
    r"|AKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"|(?i:pass(word|wd|phrase)|密码|口令|密钥)\s*[:=：]\s*\S{4,}"
    r"|\b[0-9a-f]{24,}\b"          # 24 位起就算可疑（实测那条 key 只有 31 位）
    r"|\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"
    r"|\b(?:ms|pk|rk|sk|ak|api|key|tok)[-_][A-Za-z0-9]{16,}\b)", re.I)

# 过程汇报 / 状态快照识别（2026-12-11，T24）。
# 起因：dry-run 3 个会话里 28 条 ADD 有一半是"本轮巡检 HEAD=4cf4381""79 个跟踪文件逐 blob 全等"
# 这类**当天有效、明天就过期**的状态。它们长得像事实（有数字、有专有名词），启发式分数压不住，
# 模型也漏判（23 条 NOOP 里抓到了同类，但没抓全）。
# 所以加一层**确定性规则**：命中就强制 NOOP，理由写进 gate_json 的 process_report 字段，
# 可审计、可回滚；不依赖模型心情。
# 反向保护（不能误杀的真事实）：
#   「主仓路径是 F:\AI-WORK\记忆库\repo」   —— 有路径无时间词，不动
#   「令牌只从 ... 读取，禁止打印」          —— 规则类，不动
#   「GitHub 私有仓是 masker-hash/mnemo」    —— 命名事实，不动
_PROCESS = [
    # 时间/轮次词 + 状态动词（"本轮/这次/刚刚 …… 已经/跑完/通过"）
    re.compile(r"(本轮|这次|此次|刚刚|刚才|截至|截止目前|目前为止)[^。；]{0,12}"
               r"(已经|已|跑|测|改|修|扫|查|完成|通过|推|部署)"),
    # 巡检/自检类快照
    re.compile(r"(巡检|自检|回归|复测|体检)(时|结果|发现|完成|通过|没有异常)"),
    # "巡检已完成 / 巡检通过"（2026-12-11 补：漏了"巡检已完成并通过 QQ 发送"这种写法）
    re.compile(r"(巡检|自检|回归|复测)[^。；]{0,6}(已|完成|通过)"),
    # 单次测量的数值快照（"判官测试结果为 14/20"、"第一轮 20 组测试全部失败"）。
    # 刻意不含"测试下来…是上限"这种**结论**写法：结论要留，快照不要。
    re.compile(r"(测试|复测|评测)\s*结果\s*(为|是)?\s*\d+\s*/\s*\d+"),
    # 同样的快照，但中间夹了主语（"判官测试结果：CompassJudger 准确率 14/20 = 70%"）
    re.compile(r"(测试|复测|评测)[^。；]{0,12}结果[^。；]{0,26}\d+\s*/\s*\d+"),
    re.compile(r"(第[一二三四五六七八九十\d]+轮|\d+\s*组)[^。；]{0,8}(测试|复测)[^。；]{0,10}(失败|通过|结果)"),
    # commit hash / "HEAD 停在 xxx"
    re.compile(r"(HEAD|commit|提交)\s*(停在|为|是|=|:)?\s*[0-9a-f]{7,40}\b", re.I),
    # "已完成/已改好/已推上去"
    re.compile(r"(已经|均已|都已)(改好|修好|跑完|测完|通过|完成|推上去|部署)"),
    # "N 个文件全部一致 / 逐字节相同" 这类校验快照
    re.compile(r"\d+\s*(个|条|行|次)\S{0,6}(全部|都|逐)\S{0,4}(一致|相同|相等|全等|通过)"),
    # "结果没有异常 / 未推送"
    re.compile(r"(结果|本轮)\S{0,6}(没有异常|无异常|未推送|没有推送)"),
]


def _llm(settings, prompt: str, text: str, max_tokens: int = 1200,
         timeout: float = 90.0) -> tuple[str, int, int]:
    """一次 chat/completions。返回 (content, ms, tokens)。失败抛异常，由调用方决定降级。

    2026-12-11 实测：同一条链上单次调用在 3s 到 35s 之间大幅抖动（模型侧队列），
    所以超时给到 90s 并重试一次；重试仍失败才交给调用方降级。
    """
    url = (getattr(settings, "llm_url", "") or "").rstrip("/")
    if not url or not getattr(settings, "llm_model", ""):
        raise RuntimeError("没有配置 LLM（llm_url / llm_model 为空）")
    payload = {
        "model": settings.llm_model,
        "temperature": 0,
        "max_tokens": max_tokens,
        "messages": [
            {"role": "system", "content": "你只输出 JSON 数组，不要任何解释。"},
            {"role": "user", "content": prompt + "\n\n=== 会话开始 ===\n" + text + "\n=== 会话结束 ==="},
        ],
    }
    req = urllib.request.Request(
        url + "/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer %s" % settings.llm_key if getattr(settings, "llm_key", "") else ""},
        method="POST",
    )
    t0 = time.time()
    last = None
    for attempt in (1, 2):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = json.loads(resp.read().decode("utf-8", "replace"))
            break
        except Exception as exc:
            last = exc
            if attempt == 1:
                log.info("llm 第 1 次失败（%s），重试", type(exc).__name__)
                time.sleep(1.0)
                continue
            raise last
    ms = int((time.time() - t0) * 1000)
    content = (body.get("choices") or [{}])[0].get("message", {}).get("content", "") or ""
    return content, ms, int((body.get("usage") or {}).get("total_tokens") or 0)


def _json_array(content: str) -> list:
    m = re.search(r"\[[\s\S]*\]", content or "")
    if not m:
        return []
    try:
        v = json.loads(m.group(0))
    except Exception:
        return []
    return v if isinstance(v, list) else []


def build_session_text(rows: list[dict], max_chars: int = 2500) -> str:
    """照 Mem0 的输入形状：机器拼的会话摘要 + 最近 10 轮。

    rows: [{"role":..., "content":..., "ts":...}]，已按时间升序。
    摘要刻意用"开头讲 X；结尾讲 Y"这种粗糙拼法 —— 目的是给模型锚点，不是给人读。
    """
    rows = [r for r in rows if (r.get("content") or "").strip()]
    if not rows:
        return ""
    head = " / ".join((r["content"] or "").strip()[:120] for r in rows[:2])
    tail = " / ".join((r["content"] or "").strip()[:120] for r in rows[-2:])
    summary = ("会话摘要（机器拼，仅作上下文）：开头讲 %s；结尾讲 %s" % (head, tail))[:400]
    recent = rows[-10:]
    lines = [summary, "", "最近 %d 轮：" % len(recent)]
    for i, r in enumerate(recent, 1):
        who = r.get("role") or "user"
        lines.append("[%d] %s: %s" % (i, who, (r["content"] or "").strip()[:400]))
    return "\n".join(lines)[:max_chars]


def stage1(settings, session_text: str) -> tuple[list[dict], dict]:
    """只抽不判。返回 (候选列表, 元信息)。候选已做 basic 清洗（空/超长/无 quote）。"""
    content, ms, tok = _llm(settings, STAGE1_PROMPT, session_text, max_tokens=1400)
    items = _json_array(content)
    out = []
    for it in items:
        if not isinstance(it, dict):
            continue
        text = str(it.get("text") or "").strip()
        quote = str(it.get("verbatim") or "").strip()
        if not text or len(text) > 200:
            continue
        # 没有原文片段的候选直接丢：不可溯源的事实无法审计，也无法在检索时回读
        if not quote:
            continue
        kind = str(it.get("kind") or "fact").strip()
        if kind not in ("fact", "preference", "decision", "event", "profile", "rule"):
            kind = "fact"
        try:
            conf = float(it.get("confidence") or 0.5)
        except Exception:
            conf = 0.5
        out.append({
            "text": text,
            "kind": kind,
            "confidence": max(0.0, min(1.0, conf)),
            "quote": quote[:120],
            "turn_ids": it.get("turn_ids") or [],
        })
    return out, {"ms": ms, "tokens": tok, "raw_n": len(items)}


# ---------------------------------------------------------------- T40 实验：句子锚定
# 背景（T38 实测）：stage1 一次让模型"自由挑 N 条"，条数与内容每次都不一样——
# 三次跑候选集合 Jaccard 只有 0.05~0.09，定语料双跑（输入 sha 完全相同）也是 17 vs 25 条。
# 判官（stage2）不是问题：同一批候选上判词一致率 73~89%。
# 所以这里改的是"抽什么"：候选集合由**规则切句**决定（可复现），模型只逐句判"这句要不要记"。
_SENT_SPLIT = re.compile(r"(?<=[。！？!?\n])")
_TURN_PREFIX = re.compile(r"^\[\d+\]\s*(user|assistant|system|工具)\s*[:：]\s*")

ANCHOR_PROMPT = """下面是从一段会话里按句切开的一段句子，编号从 1 开始。
逐句判断：这一句里有没有值得长期记住的东西（事实 / 偏好 / 规则 / 决定 / 事件）？

只输出 JSON 数组，每个元素：
  {"i": 句子编号, "text": "把它改写成一句陈述句（第三人称，不脑补）", "kind": "fact|preference|rule|decision|event", "confidence": 0.0-1.0, "quote": "从这一句里逐字摘录 8-40 字"}
不值得记的句子不要出现在数组里。允许一个句子都不记（输出 []）。
不许合并两个句子，不许补充句子里没有的信息。"""


def split_sentences(text: str, lo: int = 10, hi: int = 160) -> list[str]:
    """把会话文本切成句子池：按句末标点/换行切，去轮次前缀，太短丢掉、太长截断。

    这一层必须是**纯规则**的 —— 它是"候选集合可复现"的唯一保证。
    """
    out: list[str] = []
    for seg in _SENT_SPLIT.split(text or ""):
        s = _TURN_PREFIX.sub("", (seg or "").strip())
        if len(s) < lo:
            continue
        # 机器拼的摘要头不是会话内容（"会话摘要（机器拼…" / "最近 N 轮："），别让它变成候选
        if "会话摘要（机器拼" in s or re.match(r"^最近\s*\d+\s*轮", s):
            continue
        out.append(s[:hi])
    return out


def stage1_anchor(settings, session_text: str, batch: int = 15,
                  ) -> tuple[list[dict], dict]:
    """句子锚定的 stage1：规则定候选池，模型只判"哪句值得记"。"""
    sents = split_sentences(session_text)
    cands: list[dict] = []
    ms_all = tok_all = 0
    calls = 0
    for i in range(0, len(sents), batch):
        chunk = sents[i:i + batch]
        body = "\n".join("%d. %s" % (i + j + 1, s) for j, s in enumerate(chunk))
        content, ms, tok = _llm(settings, ANCHOR_PROMPT, body, max_tokens=1200)
        ms_all += ms
        tok_all += tok
        calls += 1
        for it in _json_array(content):
            if not isinstance(it, dict):
                continue
            try:
                idx = int(it.get("i") or 0) - 1
            except Exception:
                continue
            if not (0 <= idx < len(chunk)):
                continue
            src = chunk[idx]          # 锚点：这一句就是候选的来源
            text = str(it.get("text") or "").strip()
            quote = str(it.get("quote") or "").strip()
            if not text or len(text) > 200:
                continue
            # quote 必须真的出自这一句，否则退回这一句本身（不许模型自己编来源）
            if not quote or quote not in src:
                quote = src[:40]
            kind = str(it.get("kind") or "fact").strip()
            if kind not in ("fact", "preference", "decision", "event", "profile", "rule"):
                kind = "fact"
            try:
                conf = float(it.get("confidence") or 0.5)
            except Exception:
                conf = 0.5
            cands.append({"text": text, "kind": kind,
                          "confidence": max(0.0, min(1.0, conf)),
                          "quote": quote[:120], "turn_ids": []})
    return cands, {"ms": ms_all, "tokens": tok_all, "sents": len(sents), "calls": calls}


def mask_cred(text: str) -> str:
    """把凭据串替换成占位符。

    为什么必须有这一步：safe 闸门只决定"不进 memory"，但 shadow 路径仍会把候选写进
    `extract_candidate`。实测出现了一条候选正文就是真实 API key
    （"……的 API key 是 01e28d3e…"），如果原样落库，等于自己建了第二个泄露源。
    所以 DROP_SAFE 的行：正文过掩码、quote 清空。
    """
    return _CRED.sub("【凭据已脱敏】", text or "")


def process_hit(text: str) -> str:
    """命中"过程汇报"规则就返回命中的片段（用于审计），否则空串。"""
    for rx in _PROCESS:
        m = rx.search(text or "")
        if m:
            return m.group(0)[:40]
    return ""


def gate_scores(store, cands: list[dict], sim_floor: float = 0.86) -> list[dict]:
    """四道闸门改打分。返回每条候选的 gate_json。

    future_utility：启发式，不看模型（省一次调用）。命中的信号：偏好/决定/规则类 kind、
      出现数字、出现专有名词或路径；扣分项：过程性动词（"改好了/跑了一次/正在"）。
    novelty：与库里最相似的 3 条比。>= sim_floor 视为"已经记过"，novelty 降到底。
    factual：quote 是否是 text 的子序列式覆盖（关键词级），弱但便宜；stage2 的 NOOP 兜底。
    safe：凭据正则一票否决。
    """
    scored = []
    for cd in cands:
        text = cd["text"]
        quote = cd["quote"]
        g: dict[str, Any] = {}

        # --- safe
        hit = _CRED.search(text) or _CRED.search(quote)
        g["safe"] = not bool(hit)
        if hit:
            g["safe_hit"] = "credential-like"

        # --- future utility（启发式）
        fu = 0.5
        if cd["kind"] in ("preference", "decision", "rule", "profile"):
            fu += 0.25
        if re.search(r"\d", text):
            fu += 0.1
        if re.search(r"[A-Za-z][A-Za-z0-9_.\-]{2,}|[/\\][\w.\-]+", text):
            fu += 0.05
        if re.search(r"(已经|正在|刚刚|这一次|今天|刚才)(改|跑|试|看|做)", text):
            fu -= 0.25
        if re.search(r"(好的|收到|明白|谢谢)", text):
            fu -= 0.4
        ph = process_hit(text)
        if ph:
            fu -= 0.3
            g["process_report"] = ph
        g["future_utility"] = round(max(0.0, min(1.0, fu)), 2)

        # --- novelty（对库检索）
        sims: list[dict] = []
        try:
            r = store.search(text, k=3, mode="hybrid", explain=False, touch=False)
            for x in (r.get("results") or [])[:3]:
                sims.append({"id": x.get("id"),
                             "sim": round(float(x.get("score") or 0.0), 4),
                             "sim_raw": round(float(x.get("sim") or 0.0), 4),
                             # 2026-12-11：把近邻正文带出来。不给正文，第二段只能看见
                             # "id(0.76)"，没法判断"信息是不是真变了"（material difference），
                             # 于是要么乱 UPDATE，要么把重复的当新事实 ADD。
                             "title": (x.get("title") or "")[:60],
                             "text": (x.get("content") or "")[:160]})
        except Exception as exc:            # 检索失败不许阻断抽取
            log.warning("novelty 检索失败: %s", exc)
        top_sim = max([s.get("sim_raw") or 0.0 for s in sims] or [0.0])
        g["novelty"] = 0.0 if top_sim >= sim_floor else round(1.0 - top_sim, 2)
        g["top_sim"] = round(top_sim, 4)

        # --- factual：quote 的关键 token 是否都能在 text 找到（防"模型自己编"）
        toks = re.findall(r"\d+[A-Za-z%]*|[A-Za-z]{3,}", quote)
        miss = [t for t in toks if t.lower() not in text.lower()]
        g["factual"] = 1.0 if not toks else round(1.0 - len(miss) / len(toks), 2)
        if miss:
            g["factual_miss"] = miss[:5]

        scored.append({"cand": cd, "gates": g, "similar": sims})
    return scored


def decide(settings, scored: list[dict], batch: int = 8) -> list[dict]:
    """第二段：对每条候选取 ADD/UPDATE/DELETE/NOOP。失败整批降级为 NOOP（不猜）。"""
    if not scored:
        return []
    blocks = []
    for i, s in enumerate(scored):
        sims = s["similar"]
        if sims:
            # 2026-12-11（T26）：id 必须给**全串**。之前截成 10 位（"mem_4cf438"），
            # 模型没法原样抄回来，于是 UPDATE/DELETE 一直是 0 —— 不是它不想判，是抄不全。
            nb = "；".join("%s(%.2f) %s｜%s" % (x["id"], x.get("sim_raw") or 0,
                                             (x.get("title") or "")[:24],
                                             (x.get("text") or "")[:80]) for x in sims)
        else:
            nb = "（无相似）"
        blocks.append("%d) 候选：%s\n   相似记忆：%s" % (i, s["cand"]["text"], nb))

    # 2026-12-11（NOOP 归因）：原来固定 8 条一批 + `body[:3000]` 硬截断。一条候选带三个
    # 近邻就 300 字上下，8 条正好顶到 3000 —— 后面整条候选被切掉，模型从没见过它，
    # 而兜底把"没答"写成 NOOP。实测 63 条候选里 22 条（35%）是这样被判 NOOP 的。
    # 现在：按字符预算分批（绝不切断某条候选的块），没答的逐条单独重问，仍没答的
    # 记成 unjudged（与"判过说 NOOP"分开计数，不再静默吞掉）。
    BUDGET = 2200
    groups, cur, cur_len = [], [], 0
    for i, blk in enumerate(blocks):
        if cur and cur_len + len(blk) > BUDGET:
            groups.append(cur)
            cur, cur_len = [], 0
        cur.append(i)
        cur_len += len(blk) + 1
    if cur:
        groups.append(cur)

    out: list = [None] * len(scored)

    def _ask(idxs: list) -> None:
        body = "\n".join(blocks[i] for i in idxs)
        try:
            content, _ms, _tok = _llm(settings, STAGE2_PROMPT, body,
                                      max_tokens=max(300, 90 * len(idxs)))
            items = _json_array(content)
        except Exception as exc:
            log.warning("stage2 失败（%d 条）: %s", len(idxs), exc)
            return
        for it in items:
            if not isinstance(it, dict):
                continue
            k = it.get("idx")
            if not isinstance(k, int) or k not in idxs:
                continue
            a = str(it.get("action") or "").upper()
            out[k] = {"idx": k, "action": a if a in ACTIONS else "NOOP",
                      "target": str(it.get("target") or ""),
                      "reason": str(it.get("reason") or "")[:80]}

    for g in groups:
        _ask(g)
    left = [i for i, v in enumerate(out) if v is None]
    if left:
        log.info("stage2 首轮漏判 %d 条，逐条重问", len(left))
        for i in left:
            _ask([i])
    for i, v in enumerate(out):
        if v is None:
            out[i] = {"idx": i, "action": "NOOP", "target": "", "reason": "unjudged"}
    # target 校验（T26）：模型可能编 id、抄截断 id。指不到真实近邻的 UPDATE 一律降回 ADD
    # （宁可多记一条，也不能拿假 id 去改写别人）；DELETE 降为 NOOP（错删不可恢复）。
    for v in out:
        if v["action"] not in ("UPDATE", "DELETE"):
            continue
        valid = {x["id"] for x in scored[v["idx"]]["similar"]}
        if v["target"] not in valid:
            v["reason"] = ("invalid_target(%s)->%s" % (v["target"][:24] or "-",
                                                       "ADD" if v["action"] == "UPDATE" else "NOOP"))
            v["action"] = "ADD" if v["action"] == "UPDATE" else "NOOP"
            v["target"] = ""
    return out


def finalize_action(action: str, g: dict, fu_floor: float = 0.45,
                    fact_floor: float = 0.6) -> str:
    """确定性规则的唯一出口：模型的动作 + 闸门分数 → 最终动作。

    顺序是有讲究的，别调：
    1. safe 一票否决（凭据/隐私，任何情况都先挡）；
    2. 过程汇报（"本轮巡检 HEAD=xxx"）——模型判 ADD 也压回 NOOP；
    3. 近重复（sim ≥ 0.80 的 ADD）——模型对"换句话说的同一条"很不稳；
    4. 分数闸（未来价值太低 / quote 对不上原文）→ DROP_GATE。

    为什么近重复阈值放 0.80 而不是 0.70：0.70 一档里多是"同一主题、精度不同"的真新事实
    （例：gh.token 从"存于 _secrets"升级成"读取路径 + 禁止打印"），那是该 UPDATE/ADD 的。
    """
    g = g or {}
    if not g.get("safe", True):
        return "DROP_SAFE"
    if action in ("ADD", "UPDATE") and g.get("process_report"):
        return "NOOP"
    if action == "ADD" and (g.get("top_sim") or 0) >= NEAR_DUP_SIM:
        g["near_dup"] = round(g.get("top_sim") or 0, 3)
        return "NOOP"
    if action in ("ADD", "UPDATE", "DELETE") and (
            (g.get("future_utility") or 0) < fu_floor
            or (g.get("factual") or 0) < fact_floor):
        return "DROP_GATE"
    return action


def run_shadow(store, session_id: str, rows: list[dict], dry: bool = False,
               fu_floor: float = 0.45, fact_floor: float = 0.6,
               collect: list | None = None) -> dict:
    """跑一个会话：抽 → 打分 → 判 → 落 extract_candidate。返回统计。"""
    text = build_session_text(rows)
    if not text:
        return {"session": session_id, "skipped": "empty"}
    if os.environ.get("MNEMO_S1_ANCHOR", "0") == "1":
        # T40 实验开关：句子锚定（规则切句定候选池，模型只逐句判）。默认关。
        cands, meta1 = stage1_anchor(store.s, text)
    else:
        cands, meta1 = stage1(store.s, text)
    scored = gate_scores(store, cands)
    verdicts = decide(store.s, scored) if scored else []

    stats = {"session": session_id, "cand": len(cands), "add": 0, "update": 0,
             "delete": 0, "noop": 0, "dropped": 0, "saved": 0, "unjudged": 0,
             "ms1": meta1.get("ms")}
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    for s, v in zip(scored, verdicts):
        g = s["gates"]
        cd = s["cand"]
        action = finalize_action(v["action"], g, fu_floor=fu_floor, fact_floor=fact_floor)
        if action == "NOOP":
            if (v.get("reason") or "") == "unjudged":
                stats["unjudged"] += 1
            stats["noop"] += 1
        elif action.startswith("DROP"):
            stats["dropped"] += 1
        else:
            stats[action.lower()] += 1
        if collect is not None:
            collect.append({"session": session_id, "text": cd["text"], "kind": cd["kind"],
                            "conf": cd["confidence"], "quote": cd["quote"],
                            "action": action, "reason": v.get("reason", ""),
                            "gate": g, "similar": [x["id"] for x in s["similar"]]})
        if dry:
            # 控制台也不许露凭据：DROP_SAFE 的正文和落库一样先过掩码
            shown = mask_cred(cd["text"]) if action == "DROP_SAFE" else cd["text"]
            print("  [%-9s] %s | fu=%.2f nov=%.2f fact=%.2f safe=%s%s%s | %s" % (
                action, cd["kind"], g["future_utility"], g["novelty"], g["factual"],
                g["safe"], (" pr=" + g["process_report"]) if g.get("process_report") else "",
                (" unjudged") if v.get("reason") == "unjudged" else "",
                shown[:60]))
            continue
        store.db.execute(
            "INSERT INTO extract_candidate(id,session_id,scope,client,text,kind,confidence,"
            "source_ids,quote,status,action,gate_json,similar_ids,created_at,decided_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("ec_" + uuid.uuid4().hex[:16], session_id, getattr(store.s, "default_scope", "default"),
             "",
             # 凭据候选绝不原样落库：正文过掩码、quote 清空（见 mask_cred 的注释）
             (mask_cred(cd["text"]) if action == "DROP_SAFE" else cd["text"]),
             cd["kind"], cd["confidence"],
             json.dumps(cd.get("turn_ids") or [], ensure_ascii=False),
             ("" if action == "DROP_SAFE" else cd["quote"]),
             "pending" if action.startswith(("ADD", "UPDATE")) else action.lower(),
             # 判词也落库：表里没有 reason 列，就塞进 gate_json。
             # 不落就等于"存了一堆 NOOP 却不知道为什么"，人工核 precision 时无从下手。
             action, json.dumps(dict(g, reason=(v.get("reason") or "")[:120]), ensure_ascii=False),
             json.dumps([x["id"] for x in s["similar"]], ensure_ascii=False), now, now))
        stats["saved"] += 1
    if not dry and stats["saved"]:
        store.db.commit()
    return stats


def _recent_sessions(db, n: int) -> list[str]:
    return [r["session_id"] for r in db.q(
        "SELECT session_id FROM short_talk WHERE session_id IS NOT NULL AND session_id<>'' "
        "GROUP BY session_id ORDER BY max(ts) DESC LIMIT ?", (n,))]


def _session_rows(db, sid: str) -> list[dict]:
    return [dict(r) for r in db.q(
        "SELECT role, content, ts FROM short_talk WHERE session_id=? ORDER BY ts", (sid,))]


def main() -> int:
    import argparse

    from . import store as store_mod

    ap = argparse.ArgumentParser()
    ap.add_argument("--sessions", type=int, default=3)
    ap.add_argument("--session", default="")
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--out", default="", help="逐条候选落 jsonl（人工核 precision 用）")
    a = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    st = store_mod.MemoryStore(store_mod.Settings.from_env())
    sids = [a.session] if a.session else _recent_sessions(st.db, a.sessions)
    total = {"cand": 0, "add": 0, "update": 0, "noop": 0, "dropped": 0, "saved": 0,
             "unjudged": 0}
    collect: list = []
    for sid in sids:
        rows = _session_rows(st.db, sid)
        if len(rows) < 3:
            print("%-16s 轮数 %d，跳过" % (sid[:16], len(rows)))
            continue
        s = run_shadow(st, sid, rows, dry=a.dry, collect=collect)
        print("%-16s 轮数=%-3d 候选=%-2d ADD=%-2d NOOP=%-2d(未判 %d) DROP=%-2d %sms"
              % (sid[:16], len(rows), s.get("cand", 0), s.get("add", 0), s.get("noop", 0),
                 s.get("unjudged", 0), s.get("dropped", 0), s.get("ms1")))
        for k in total:
            total[k] += s.get(k, 0) or 0
    print("\n合计：候选 %(cand)d，ADD %(add)d，UPDATE %(update)d，NOOP %(noop)d"
          "（其中模型没答 %(unjudged)d），DROP %(dropped)d，落库 %(saved)d" % total)
    if a.out and collect:
        with open(a.out, "w", encoding="utf-8") as fh:
            for row in collect:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        print("逐条候选 -> %s（%d 条）" % (a.out, len(collect)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())