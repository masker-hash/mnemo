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
import re
import time
import urllib.error
import urllib.request
import uuid
from typing import Any

from .ratelimit import (RateLimited, guard, note as rl_note, remaining as rl_remaining,
                        retry_after_seconds)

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
7. 说话人归属（按行首标号判，别按语气猜）：
   - 标"主人"的才是用户本人的事，可以写成"用户……"；
   - 标"助手"是 AI 的回复，它的承诺/说法不能写成用户的事实；
   - 标"对方"是别人说的话，只能写成"某人说……/与某人谈到……"，不得写成"用户提出/用户认为"。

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

# 日任务分窗默认：整场一次调用会静默截尾（而且水位只在分窗模式下生效）。
# 12 是 T31 实测过的档位（分窗覆盖率 100%、单场 62 轮约 5 分钟）。
NIGHTLY_WINDOW = 12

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
#   「主仓路径是 <repo>\repo」   —— 有路径无时间词，不动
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
    # ---- 2026-12-11（T41）补的三类漏网快照 ----
    # 原来那条"数字+量词 … 全部/都/逐 … 一致/相同/相等"要求这几个字紧挨着，
    # 于是「79 个跟踪文件逐 blob 全等，比昨天多了 1 个文件」整句漏过去了
    # （中间夹了拉丁词和空格）。放宽成允许空格与英文，但整段限长，且**带教训的句子不拦**
    # （「之前一直失败，根源是打印中文时崩溃」这种是经验，不是快照）。
    re.compile(r"\d+\s*(个|条|行|次)[^。；]{0,10}(全部|都|逐)[^。；]{0,8}(一致|相同|相等|全等|通过)"
               r"(?![^。；]{0,12}(根源|原因|因为))"),
    # 「远端 main 为 4cf4381，与主仓两端 HEAD 相等」——原规则只认 HEAD/commit 后面跟"为"，
    # 句子主语写成"远端 main 为 <hash>"就漏了。
    re.compile(r"(远端|本地|origin|上游)\s*(main|master|HEAD)?\s*(为|是|=|:)\s*[0-9a-f]{7,40}\b", re.I),
    re.compile(r"HEAD[^。；]{0,6}(相等|一致|相同)"),
    # 「全量扫描：26 个提交的 blob 里真正敏感的只有 1 个」——一次性排查结论。
    re.compile(r"(扫描|排查|梳理)[^。；]{0,30}(只有|仅|就)\s*\d+\s*(个|条|处)"
               r"(?![^。；]{0,12}(根源|原因|因为))"),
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
    # 2026-12-14：冷却期内不打网络（线上 429 会连成一片，见 mnemo/ratelimit.py 的说明）
    guard()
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
        except urllib.error.HTTPError as exc:
            # 429/503 是「让对方喘口气」，不是这条数据有问题：记住冷却时间，
            # 交给调用方在批次层面停下，既不重试、也不算一次失败。
            if exc.code in (429, 503):
                sec = retry_after_seconds(getattr(exc, "headers", None))
                rl_note(sec)
                raise RateLimited("模型端返回 %s，冷却 %.1f 秒" % (exc.code, sec)) from exc
            last = exc
            if attempt == 1:
                log.info("llm 第 1 次失败（%s），重试", type(exc).__name__)
                time.sleep(1.0)
                continue
            raise last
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
        _role = (r.get("role") or "user")
        _tk = (r.get("talker") or "")
        # 第32层续：白板一个表里装着主人、QQ 对方、助手三方。只写 role 时
        # QQ 私聊里对方说的话会被模型当成"用户提出"（实测已进库两次），
        # 所以这里把说话人标出来，prompt 第 7 条按这个标号判归属。
        if _role == "assistant":
            who = "助手"
        elif _tk == "owner" or not _tk:
            who = "主人"
        else:
            who = "对方"
        lines.append("[%d] %s: %s" % (i, who, (r["content"] or "").strip()[:400]))
    return "\n".join(lines)[:max_chars]


def _window_plan(rows: list[dict], window: int = 12, overlap: int = 4,
                 max_chars: int = 2500, start: int = 0) -> list[dict]:
    """切窗的唯一实现：返回 [{"first": 起点, "until": 覆盖到第几轮, "texts": [段...]}]。

    first/until 是给断点续抽用的（2026-12-12 加）：夜间任务预算到点时只能停在**窗界**上，
    水位必须推到"最后一个抽完的窗覆盖到的位置"，不能一把推到会话末尾 —— 否则被打断
    时中间那截（比如 1785 轮里 600~1400 轮）就永远抽不到了。
    """
    rows = [r for r in rows if (r.get("content") or "").strip()]
    if not rows:
        return []
    head = " / ".join((r["content"] or "").strip()[:120] for r in rows[:2])
    tail = " / ".join((r["content"] or "").strip()[:120] for r in rows[-2:])
    summary = ("会话摘要（机器拼，仅作上下文）：开头讲 %s；结尾讲 %s" % (head, tail))[:400]

    window = max(3, int(window))
    overlap = max(0, min(int(overlap), window - 1))
    step = window - overlap
    start = max(0, min(int(start or 0), len(rows)))
    first = max(0, start - overlap)      # 往前带一点，接得上
    starts, s = [], first
    while s < len(rows):
        starts.append(s)
        if s + window >= len(rows):
            break
        s += step

    plan = []
    for s in starts:
        chunk = rows[s:s + window]
        plan.append({"first": s, "until": min(s + window, len(rows)),
                     "texts": _pack_window(summary, chunk, s, len(rows), max_chars)})
    return plan


def build_session_window_spans(rows: list[dict], window: int = 12, overlap: int = 4,
                               max_chars: int = 2500, start: int = 0) -> list[dict]:
    """带区间信息的切窗结果（预算中断时用来精确推水位）。"""
    return _window_plan(rows, window=window, overlap=overlap,
                        max_chars=max_chars, start=start)


def build_session_windows(rows: list[dict], window: int = 12, overlap: int = 4,
                          max_chars: int = 2500, start: int = 0) -> list[str]:
    """把整段会话切成重叠窗口，每个窗口都带同一个摘要锚点。

    为什么要有这条路（2026-12-11 实测）：原来只取**最近 10 轮** + 400 字摘要，
    214 轮的会话实际送进模型只有 1404 字 = **5.8%**；175 轮 11.8%；62 轮 24.6%。
    也就是说长会话的大部分内容模型从没见过 —— 这既解释了"同一会话连跑两次
    候选 15 / 43"的抖动（窗口太小，最后 10 轮怎么理解都能翻盘），也解释了
    为什么库里长期记不住开场讲定的东西。

    2026-12-11 补两处：
    1. `start`：断点续抽。从第 start 轮往后切，前面留 overlap 轮当接续上下文，
       这样夜间任务只抽新增内容，不用把整场重抽一遍（258s/场降到按增量算）。
    2. 不再静默截断：原来每窗最后是 `[:max_chars]`，超了直接把尾切掉、不报错。
       实测 `doubao-manual`（749 轮）有 26/94 个窗超限、截掉 6.9% 正文字。
       现在改为按轮界拆成多段，全部送进去。

    切法只有 `_window_plan` 一份实现，这里只把文本拍平（保持旧签名不变）。
    """
    return [t for w in _window_plan(rows, window=window, overlap=overlap,
                                    max_chars=max_chars, start=start)
            for t in w["texts"]]


def _pack_window(summary: str, chunk: list[dict], offset: int, total: int,
                 max_chars: int) -> list[str]:
    """一个窗按字符预算装箱；超了就分成连续几段，每段都带区间标题。"""
    items = []
    for i, r in enumerate(chunk, 1):
        who = r.get("role") or "user"
        items.append((offset + i, "[%d] %s: %s" % (
            offset + i, who, (r["content"] or "").strip()[:400])))
    if not items:
        return []
    out, cur, cur_len = [], [], 0
    for abs_no, ln in items:
        if cur and cur_len + len(ln) + 1 > max_chars:
            out.append(cur)
            cur, cur_len = [], 0
        cur.append((abs_no, ln))
        cur_len += len(ln) + 1
    if cur:
        out.append(cur)
    texts = []
    for seg in out:
        a, b = seg[0][0], seg[-1][0]
        head = "%s\n\n第 %d–%d 轮（共 %d 轮%s）：" % (
            summary, a, b, total, "，本窗续段" if seg is not out[0] else "")
        texts.append(head + "\n" + "\n".join(x[1] for x in seg))
    return texts



def _norm(t: str) -> str:
    return "".join((t or "").split()).lower()


def _bigrams(t: str) -> set:
    s = _norm(t)
    return {s[i:i + 2] for i in range(max(0, len(s) - 1))}


def merge_candidates(cands: list[dict], th: float = 0.85) -> list[dict]:
    """跨窗口合并候选：同一件事被两个窗口抽到，只留一条（保留更长的那条）。"""
    kept: list[dict] = []
    grams: list[set] = []
    for cd in cands:
        g = _bigrams(cd.get("text") or "")
        hit = -1
        for i, kg in enumerate(grams):
            if not g or not kg:
                if _norm(cd.get("text")) == _norm(kept[i].get("text")):
                    hit = i
                    break
                continue
            inter = len(g & kg)
            if inter / len(g | kg) >= th:
                hit = i
                break
        if hit < 0:
            kept.append(cd)
            grams.append(g)
        elif len(cd.get("text") or "") > len(kept[hit].get("text") or ""):
            kept[hit] = cd
            grams[hit] = g
    return kept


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


# ---------------------------------------------------------------- T41：多跑共识闸（不采用，见下）
# 试过"跑两次 stage1 取交集"，实测不划算，发布候选里**没有**这段代码：
#   · 2 跑取交集在真会话上把召回打穿：候选 22 → 3（14%）、ADD 7 → 2。stage1 两次抽的是
#     **不同的事实**，不是同一批事实换个说法，所以交集不是降噪而是砍内容；
#   · 3 跑并集 ≥2 能留 37/61，但要 3 倍 stage1 调用，精度只从约六成抬到七成。
# 实现留在实验分支 `exp/t41-consensus`（`9e18b56`）当记录，要看再取。
# 同一轮里**过程汇报正则的补充是采用的**（见 _PROCESS 末尾四行），那部分零成本、有实测收益。
# ------------------------------------------------- 第三段（可选）：写入前"还有用吗"
# 2026-12-11（T11/T35 收口）：人工核证明"正则过滤"与"词面去重"都不泛化 ——
# 两个 holdout 共 59 条 ADD，四条正则在新会话上命中 0，字二元 Jaccard 最高 0.29、聚出 0 簇，
# 严格口径 precision 只有 29%~42%（全留的基线）。噪声不是句式问题，是"一次性项目细节"
# 在语法上完全像合格事实（"空库 135MB、万条 184MB""手机 492px 被撑到 779px"）。
# 只有"问一句它两年后还有没有用"能分开：同 prompt、三个全新会话盲测，
# precision 42%→80%（逐条）/100%（批量），recall 62%（见 T11 报告第十节）。
# 默认关（policy.extract.utility_judge=0）：这是多发一次 LLM 调用的行为变更，
# 要在副本上核过才允许开。失败一律"按没判过处理"= 不改动作 ——
# 判官只是精度改进项，不是安全网（安全由 safe 一票否决管），没判过就不该改变原行为。
UTILITY_PROMPT = """你在给一个「个人长期记忆库」做写入前审核。这个库的用途是：几个月、两年之后，人和助手提问时从这里翻出还用得上的东西，避免重复踩坑、重复解释。

判据（严格按这个来，别按句子通不通顺来）：
值得留：用户做过的决定或偏好；可复用的工程事实、缺陷根因与修法；系统架构与口径（几个库、各管什么）；用户自身长期不变的特点；可复用的路径或命令。
不值得留：一次性的过程与当前状态（"现在有 8 个页签""改动前只有一层"）；一次性的测量数字（内存多少 MB、像素多宽、越界几个）；同一个问题的多个侧面碎片（同一个 bug 的六种说法）；模糊的自我评价（"挑得很准""没有直接答错，而是承认不知道"）。
提醒：这些不该留的条目读起来都像合格的事实句。真正的判据是——两年后它还成立吗、还指得动吗、看了能少踩一次坑吗。

候选记忆在文末，编号从 1 开始。只输出 JSON 数组，每条对应一条候选，不要解释：
[{"i":1,"keep":true,"why":"不超过25字"}]"""


def _judge_parse(content: str, start: int, n: int) -> dict[int, tuple[bool, str]]:
    """把一批判官的返回答案对到分块内的下标上。对不上就少对，绝不硬对位。"""
    items = [it for it in _json_array(content) if isinstance(it, dict)]
    want = list(range(start + 1, start + 1 + n))
    # 2026-12-11 实测踩到的坑：模型偶尔从 0 开始编号、或乱序，若照 i-1 硬对位，
    # 会把 A 的结论按到 B 头上（实测一次 12 条整体错位，ADD 从 2 变成 6）。
    try:
        nums = [int(it.get("i")) for it in items]
    except (TypeError, ValueError):
        nums = []
    if nums == want:
        pairs = list(zip([x - start - 1 for x in nums], items))
    elif len(items) == n:
        log.info("utility 判官编号不对位（前几个 %s），改按返回顺序对位", nums[:6])
        pairs = list(zip(range(len(items)), items))
    else:
        log.warning("utility 判官条数不符（%d/%d），整组按没判过处理", len(items), n)
        return {}
    out = {pos: (bool(it.get("keep")), str(it.get("why") or "")[:40]) for pos, it in pairs}
    if len(out) < n:
        log.info("utility 判官漏答 %d/%d 条（漏的按没判过=不改动作）", n - len(out), n)
    return out


def judge_utility(settings, texts: list[str], group: int = 12, timeout: float = 60.0,
                  votes: int = 1) -> dict[int, tuple[bool, str]]:
    """对候选逐批判"还有用吗"。返回 {输入下标: (keep, why)}；没答的不出现在结果里。

    votes>1 时同批并发问多次取**过半**（2/3）：2026-12-11 实测 temperature=0 也不稳，
    同一批 27 条连跑三次，precision 在 62%~89% 之间跳（±20 点），单跑不足以做结论。
    某条票数不足（有几次没答）按"没判过"处理 = 不改动作；票数对半按 keep。
    """
    out: dict[int, tuple[bool, str]] = {}
    votes = max(1, int(votes))
    for start in range(0, len(texts), group):
        chunk = texts[start:start + group]
        body = "\n".join("%d) %s" % (start + i + 1, t) for i, t in enumerate(chunk))

        def _one() -> dict:
            try:
                content, _ms, _tok = _llm(settings, UTILITY_PROMPT, body,
                                          max_tokens=max(200, 70 * len(chunk)), timeout=timeout)
            except Exception as exc:
                log.warning("utility 判官失败（%d 条，这一票作废）: %s", len(chunk), exc)
                return {}
            return _judge_parse(content, start, len(chunk))

        if votes == 1:
            runs = [_one()]
        else:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=votes) as ex:
                runs = list(ex.map(lambda _: _one(), range(votes)))
        runs = [r for r in runs if r]
        if not runs:
            continue
        for pos in range(len(chunk)):
            ballots = [r[pos] for r in runs if pos in r]
            if not ballots:
                continue
            yes = sum(1 for keep, _w in ballots if keep)
            keep = yes * 2 >= len(ballots)
            why = next(w for k, w in ballots if k == keep)
            if 0 < yes < len(ballots):
                log.info("utility 判官票数不一致（%d/%d keep）：%s", yes, len(ballots),
                         chunk[pos][:24])
            # 必须用**绝对下标**：一批超过 group（12）条时会分成多组，
            # 按批内下标写会把第二批的结论覆盖到第一批头上（实测 21 条 ADD 时 9 条串位）。
            out[start + pos] = (keep, why)
    return out


# ── 同批语义去重（2026-12-11 夜加） ────────────────────────────────────────
# 为什么需要：字面 0.85 合并只压掉 232→214（7.6%）；判官按"两年后还有用吗"判，
# 判不出"这两句是不是同一件事"。实测会话 d 判官留下的 24 条里，第 13、14 条是
# 同一件备份事实的两遍说法（"第一套在 /share/Container/mnemo/backups/<日期>/，
# 由 backup.sh 每天 03:50 写"），两条都过了判官，落库就是两条同义记忆。
# 之前已证伪"字面去重能当精度杠杆"（holdout 最高 Jaccard 0.29），所以这里用模型
# 判一次，只列"有重复的组"。没答/格式不对一律**不合并**（宁可两条，不要错删）。
DEDUPE_PROMPT = """你在给一个「个人长期记忆库」做写入前的同批去重。

下面是同一场会话刚抽出来、已经通过"两年后还有用吗"审核的 N 条事实，编号从 1 开始。
任务：找出其中讲同一件具体事情的条目，每组只保留信息最完整、最自足的那一条。

不算重复（这些都别并）：
- 同一主题下的不同事实（同一个文件的不同缺陷、同一个系统的不同口径）；
- 同一件事的不同层次（现象 vs 根因 vs 修法）；
- 相互补充的两半（谁负责什么、分几步做）。

算重复：
- 同一件事实的两遍表述（句式不同、详略不同、一条带日期一条不带）；
- 同一个决定/同一条规矩说了两遍；
- 同一个路径、命令、URL 说了两遍；
- **一条只是另一条的组成部分**：短句是长句里的一个子句/条件/结论的一半，且并进长句后不丢信息
  （例："windows 3.10/3.13 之前一直失败" 与 "…之前 CI 一直失败，根源是打印中文崩溃" 算重复）。

只输出 JSON 数组，只列**有重复的组**，不要解释：
[{"keep":1,"dup":[3,7]}]
没出现在结果里的条目视为不重复。"""


def _dedupe_parse(content: str, start: int, n: int) -> dict[int, int]:
    """把一批去重结论对到**绝对下标**上。返回 {要丢的下标: 保留下标}。

    规矩与判官一致：编号必须严格落在本批 1..n 内，越界/自指/冲突一律整组放弃
    （去重是精度改进项，失败按"没合并"处理，不许错删）。
    """
    items = [it for it in _json_array(content) if isinstance(it, dict)]
    want = list(range(start + 1, start + 1 + n))
    out: dict[int, int] = {}
    kept_set: set[int] = set()
    for it in items:
        try:
            k = int(it.get("keep"))
        except (TypeError, ValueError):
            continue
        dups = it.get("dup")
        if not isinstance(dups, list):
            continue
        try:
            ds = [int(x) for x in dups]
        except (TypeError, ValueError):
            log.info("去重组里有非数字编号，整组放弃：%s", str(dups)[:40])
            continue
        if k not in want or not ds or any(x not in want for x in ds) or k in ds:
            log.info("去重组编号越界或自指，整组放弃：keep=%s dup=%s", k, ds)
            continue
        k_abs = k - 1
        if k_abs in out:                    # 别人已经把它并掉了，不能再当保留项
            log.info("去重冲突：%d 已被合并，本组放弃", k)
            continue
        kept_set.add(k_abs)
        for x in ds:
            x_abs = x - 1
            if x_abs in kept_set or x_abs in out:
                continue                    # 先到先得，不重复丢
            out[x_abs] = k_abs
    return out


def _dedupe_vote(runs: list[dict[int, int]], need: int) -> dict[int, int]:
    """多票合并：同一对（丢→留）至少 need 票才算，保留项取票数最多的那个。"""
    tally: dict[int, dict[int, int]] = {}
    for r in runs:
        for drop, keep in r.items():
            tally.setdefault(drop, {}).setdefault(keep, 0)
            tally[drop][keep] += 1
    out: dict[int, int] = {}
    for drop, keeps in tally.items():
        keep, n = max(keeps.items(), key=lambda kv: kv[1])
        if n >= need:
            out[drop] = keep
    # 一票可能说"把 X 并进 Y"、另一票说"把 Y 并进 X"，取票多的方向，别互相抵消
    for drop, keep in list(out.items()):
        if keep in out:
            if out[keep] == drop:
                drop_n, keep_n = out[drop], out[keep]
                out.pop(drop if drop_n < keep_n else keep, None)
    return out


def dedupe_semantic(settings, texts: list[str], group: int = 20,
                    timeout: float = 60.0, votes: int = 1) -> dict[int, int]:
    """同批事实语义去重。返回 {输入下标: 保留下标}；没答的批不合并。

    group=20：一批 20 条时 prompt 约 1200 字，模型一屏能看完；超过 20 条跨批的
    重复查不出来（已知限制），晋升时用 group=整批规避。

    votes>1：同一批问多次取多数。2026-12-12 实测去重自己也会抖——同一批 35 条
    两次跑，合并数 16 / 14，f 那 64 条两次都并 9 条但并的**不是同一批对**
    （"Google 账号"那对一次在、一次不在）。去重是删内容，所以宁可多问两次。
    """
    votes = max(1, int(votes))
    out: dict[int, int] = {}
    need = votes // 2 + 1 if votes > 1 else 1
    for start in range(0, len(texts), group):
        chunk = texts[start:start + group]
        if len(chunk) < 2:
            continue
        body = "\n".join("%d) %s" % (start + i + 1, t) for i, t in enumerate(chunk))

        def _one() -> dict[int, int]:
            try:
                content, _ms, _tok = _llm(settings, DEDUPE_PROMPT, body,
                                          max_tokens=max(120, 40 * len(chunk)),
                                          timeout=timeout)
            except Exception as exc:
                log.warning("语义去重失败（%d 条，这一票作废）: %s", len(chunk), exc)
                return {}
            return _dedupe_parse(content, start, len(chunk))

        if votes == 1:
            runs = [_one()]
        else:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=votes) as ex:
                runs = list(ex.map(lambda _: _one(), range(votes)))
        runs = [r for r in runs if r]
        if not runs:
            continue
        got = runs[0] if len(runs) == 1 else _dedupe_vote(runs, min(need, len(runs)))
        out.update(got)
    return out


def _dedupe_enabled(store) -> bool:
    try:
        pol = store.db.policy() or {}
        return bool(int(pol.get("extract.semantic_dedupe", 0) or 0))
    except Exception:
        return False


def _dedupe_votes(store, key: str = "extract.dedupe_votes", default: int = 1) -> int:
    try:
        pol = store.db.policy() or {}
        return max(1, int(pol.get(key, default) or default))
    except Exception:
        return default


def _judge_enabled(store) -> bool:
    try:
        pol = store.db.policy() or {}
        return bool(int(pol.get("extract.utility_judge", 0) or 0))
    except Exception:
        return False


def _judge_votes(store) -> int:
    try:
        pol = store.db.policy() or {}
        return max(1, int(pol.get("extract.utility_judge_votes", 3) or 3))
    except Exception:
        return 3


def _window_turns(store) -> int:
    """分窗轮数。默认 12（与 nightly 的 NIGHTLY_WINDOW 同一个值）。

    2026-12-13 起默认表里 `extract.window_turns` 就是 12；这里的 fallback 也改成
    12，免得"表里没这个键"的老库退回"只取最近 10 轮"——同一份代码两种窗口大小
    是最难查的那种差异。
    """
    try:
        pol = store.db.policy() or {}
        return max(0, int(pol.get("extract.window_turns", 12) or 12))
    except Exception:
        return 12


# ── 晋升：把 extract_candidate 里的 ADD 真正写成记忆（2026-12-12 加） ─────────
# 之前这条链是断的：抽取把 ADD 写进影子表，表注释写"人工看过精度才允许 promote"，
# 但代码里没有任何 promote —— 也就是说前面所有抽取工作永远到不了 memory。
# 现在补上，规矩照 inbox_promote：走 remember(force=True)（此处已由判官+去重背书），
# 只处理 status=pending 且 action=ADD；UPDATE 要改已有条目（需要目标 id），留人工。
PROMOTE_ACTOR = "extract-promote"


def _day_start_utc() -> str:
    """今天（按本机时区）零点的 UTC 串。decided_at 存的是 UTC，所以要比这个。"""
    lt = time.localtime()
    start = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(start))


def _clamp_by_daily_cap(limit: int, cap: int, used: int) -> int:
    """日配额夹紧：cap<=0 表示不限；配额用完返回 0。纯函数，便于单测。"""
    if cap <= 0:
        return limit
    return max(0, min(int(limit), int(cap) - int(used)))


def _promote_daily_cap(store) -> int:
    try:
        pol = store.db.policy() or {}
        return max(0, int(pol.get("extract.promote_daily_cap", 0) or 0))
    except Exception:
        return 0


def promote_used_today(store) -> int:
    """今天已经晋升（含并入）多少条 —— 日配额按这个数算，重启也不丢。"""
    try:
        return int(store.db.q(
            "SELECT COUNT(*) c FROM extract_candidate WHERE status IN ('promoted','merged') "
            "AND decided_at >= ?", (_day_start_utc(),))[0]["c"])
    except Exception:
        return 0


def _promote_cfg(store) -> tuple[int, int]:
    """(每轮上限, 最小正文长度)。policy 没配就用保守默认。"""
    try:
        pol = store.db.policy() or {}
        cap = int(pol.get("extract.promote_per_run", 20) or 20)
        min_chars = int(pol.get("extract.promote_min_chars", 8) or 8)
    except Exception:
        cap, min_chars = 20, 8
    return max(0, cap), max(1, min_chars)


def gate_unpromotable(store, actor: str = "gate", limit: int = 500) -> dict:
    """把"类型不在晋升白名单"的 pending 候选当场落定（0.6.4，2026-12-12）。

    病：`extract.promote_kinds` 设成 `rule,decision` 之后，`promote_pending` 的 SQL 只按这两类挑，
    其余 kind（fact / event / preference / profile）**永远选不中**，于是一直停在 pending，
    攒到 `extract.pending_ttl_days`（14 天）才过期。线上实测：405 条 pending 里 359 条是这种
    "永远不会被处理"的死 pending —— 判官给的理由还全是"该入库"，只是类型闸门把它们拦在门外、
    又不给落定。队列因此只增不减，看着像"判官不干活"。

    做法：这类候选不是"等着审"，是"审完就否"，直接标 `type_gated`（保留行与 quote 可复盘），
    不占 pending、不进库、不影响检索。kinds 为空（旧行为：全部放行）时本函数不动作。
    若以后放开类型想回收这些条目：
        UPDATE extract_candidate SET status='pending' WHERE status='type_gated' AND kind='fact'
    """
    try:
        raw = str(store.db.policy().get("extract.promote_kinds", "") or "")
    except Exception:
        raw = ""
    kinds = [k.strip() for k in raw.split(",") if k.strip()]
    if not kinds:
        return {"gated": 0, "note": "kinds-empty（全部放行，无需落定）"}
    ph = ",".join("?" * len(kinds))
    rows = store.db.q(
        "SELECT id FROM extract_candidate WHERE status='pending' AND action='ADD' "
        "AND kind NOT IN (%s) LIMIT ?" % ph, tuple(kinds + [limit]))
    if not rows:
        return {"gated": 0, "kinds": ",".join(kinds)}
    now_s = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    n = 0
    with store.db.lock:
        for r in rows:
            store.db.execute(
                "UPDATE extract_candidate SET status='type_gated', decided_at=? "
                "WHERE id=? AND status='pending'", (now_s, r["id"]))
            n += 1
        store.db.commit()
    if n:
        try:
            store.db.oplog("extract_gate", "extract_candidate",
                           {"gated": n, "kinds": ",".join(kinds)}, actor=actor)
        except Exception:
            log.warning("gate oplog failed")
    return {"gated": n, "kinds": ",".join(kinds)}


def expire_stale_pending(store, days: float | None = None, actor: str = "scheduler") -> dict:
    """超期未晋升的候选直接过期（2026-12-12）。

    病：夜审每晚产候选，晋升腿关着（extract.nightly_promote=0），pending 只进不出，
    129 条堆着、最老的从 12-11 06:24 一直等，24 小时晋升 0 条。

    候选不是常驻资产。一件"当时值得记的事"放两周没人认领，多半就是过程碎屑——
    实测这批里大量是「优化过程中发现…」「线上版本是 73114f2」「库副本 active 是 2936」
    这种"我今晚干了什么"，写进长期库只会稀释向量、拖累检索。
    所以给队列一个寿限：到点标 expired（保留行、保留 quote，能复盘漏了什么），
    但不进库、不占 pending。policy `extract.pending_ttl_days` 控制，<=0 为关闭。
    """
    import datetime as _dt
    if days is None:
        try:
            days = float(store.db.policy().get("extract.pending_ttl_days", 0) or 0)
        except Exception:
            days = 0.0
    if days <= 0:
        return {"expired": 0, "note": "ttl-off（extract.pending_ttl_days<=0）"}
    cutoff = (_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = store.db.q(
        "SELECT id FROM extract_candidate WHERE status='pending' AND created_at<?", (cutoff,))
    if not rows:
        return {"expired": 0, "days": days, "cutoff": cutoff}
    now_s = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    n = 0
    with store.db.lock:
        for r in rows:
            store.db.execute(
                "UPDATE extract_candidate SET status='expired', decided_at=? WHERE id=? AND status='pending'",
                (now_s, r["id"]))
            n += 1
        store.db.commit()
    if n:
        try:
            store.db.oplog("extract_expire", "extract_candidate",
                           {"expired": n, "days": days, "cutoff": cutoff}, actor=actor)
        except Exception:
            log.warning("expire oplog failed")
    return {"expired": n, "days": days, "cutoff": cutoff}


def promote_pending(store, limit: int | None = None, dry: bool = True,
                    session_id: str = "", actor: str = PROMOTE_ACTOR,
                    batch_dedupe: bool | None = None, dedupe_fn=None,
                    daily_cap: int | None = None) -> dict:
    """把待审的 ADD 候选晋升成记忆。返回 {promoted, merged, skipped, dup_skipped, items}。

    dry=True 只列清单不动库（默认 dry —— 写库是不可逆的，必须显式要求）。
    幂等：status 一旦改成 promoted/merged/dup_skipped 就不会再被选中。

    batch_dedupe：晋升前先对**本批**做一次语义去重。2026-12-12 实测必须开：
    写入端 remember(dedupe=True) 只按字面/相似度并，抓不到换词的说法——29 条老候选里
    它只并了 1 条，而"授权能扫描≠能随便转用邮箱内容"和"能扫描≠能随便查看或转发"
    这种两遍说法两条都进了库。这里先问一次模型，重复的标 dup_skipped、不写。
    """
    cap, min_chars = _promote_cfg(store)
    limit = cap if limit is None else max(0, int(limit))
    if limit <= 0:
        return {"promoted": 0, "merged": 0, "skipped": 0, "dup_skipped": 0,
                "items": [], "note": "limit=0"}
    # 日配额：实测一晚 120 轮能留 72 条 ADD（未去重），按均值一个月 +1700 条，
    # 不设上限就会把库灌爆。cap<=0 表示不限（默认），生产上由用户决定填多少。
    cap_daily = _promote_daily_cap(store) if daily_cap is None else max(0, int(daily_cap))
    if cap_daily > 0:
        used = promote_used_today(store)
        limit = _clamp_by_daily_cap(limit, cap_daily, used)
        if limit <= 0:
            return {"promoted": 0, "merged": 0, "skipped": 0, "dup_skipped": 0, "items": [],
                    "note": "daily-cap %d/%d 已满" % (used, cap_daily)}
    if batch_dedupe is None:
        batch_dedupe = _promote_dedupe_enabled(store)
    sql = ("SELECT id,session_id,scope,text,kind,confidence,quote FROM extract_candidate "
           "WHERE status='pending' AND action='ADD'")
    params: list = []
    # 2026-12-12：自动晋升只放行指定 kind。实测 127 条待审里九成是"今晚干了什么"
    # （提交号、层号、验收数字、实验过程），真正跨时间还有用的只有 rule 与 decision。
    # policy `extract.promote_kinds` 为空=旧行为（全部），生产设 "rule,decision"。
    try:
        _kinds_raw = str(store.db.policy().get("extract.promote_kinds", "") or "")
    except Exception:
        _kinds_raw = ""
    _kinds = [k.strip() for k in _kinds_raw.split(",") if k.strip()]
    if _kinds:
        sql += " AND kind IN (%s)" % ",".join("?" * len(_kinds))
        params.extend(_kinds)
    if session_id:
        sql += " AND session_id=?"
        params.append(session_id)
    tail = " ORDER BY created_at LIMIT ?"

    # 2026-12-12（T36 之后）：纯 FIFO 会让历史积压把新条目压几天。实测 40 条配额里
    # 19 条是库里原有的老 pending，三场新抽的 75 条 ADD 只落进去 21 条。积压一多，
    # 「今晚抽到的新事」要排好几晚才进库，夜跑的效果会被延迟吃掉。
    # share>0 时先按"最近 N 天"取一部分（新优先），剩下的仍按 FIFO 补齐。
    # 默认 0 = 一位不改的旧行为。
    try:
        _pol = store.db.policy() or {}
        share = max(0.0, min(1.0, float(_pol.get("extract.promote_fresh_share", 0) or 0)))
        fresh_days = max(0.5, float(_pol.get("extract.promote_fresh_days", 3) or 3))
    except Exception:
        share, fresh_days = 0.0, 3.0

    rows: list[dict] = []
    if share > 0 and limit > 0:
        from datetime import datetime, timedelta, timezone
        import math as _math
        want_fresh = min(limit, int(_math.ceil(limit * share)))
        cutoff = (datetime.now(timezone.utc) - timedelta(days=fresh_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        rows = [dict(r) for r in store.db.q(
            sql + " AND created_at>=?" + " ORDER BY created_at DESC LIMIT ?",
            tuple(params + [cutoff, want_fresh]))]
    _have = [r["id"] for r in rows]
    left = max(0, limit - len(rows))
    if left:
        q = sql
        p2 = list(params)
        if _have:
            q += " AND id NOT IN (%s)" % ",".join("?" * len(_have))
            p2.extend(_have)
        rows.extend(dict(r) for r in store.db.q(q + tail, tuple(p2 + [left])))
    if not rows:
        return {"promoted": 0, "merged": 0, "skipped": 0, "dup_skipped": 0, "items": []}

    dups: dict[int, int] = {}
    if batch_dedupe and len(rows) > 1:
        texts = [(r.get("text") or "").strip() for r in rows]
        # 一次问完整批：晋升一批通常 ≤30 条，group=20 会把它切成 20+9 两批，
        # 跨批的同义两条查不出来（实测 29 条老候选里"授权能扫描两版""发布仓停用两版"
        # 就是这么漏的）。超过 40 条才切批，切批的那部分仍按已记录的限制处理。
        grp = max(20, min(len(texts), 40))
        try:
            dups = (dedupe_fn(store, texts) if dedupe_fn
                    else dedupe_semantic(store.s, texts, group=grp,
                                         votes=_dedupe_votes(store, "extract.promote_dedupe_votes", 3)))
        except Exception as exc:
            log.warning("晋升前语义去重失败，本批按不去重处理: %s", exc)
            dups = {}

    items: list[dict] = []
    promoted = merged = skipped = dup_skipped = 0
    for i, r in enumerate(rows):
        text = (r.get("text") or "").strip()
        if len(text) < min_chars:
            skipped += 1
            items.append({"id": r["id"], "ok": False, "reason": "too-short"})
            continue
        if i in dups:
            dup_skipped += 1
            keeper = (rows[dups[i]].get("text") or "").strip()
            if not dry:
                store.db.execute(
                    "UPDATE extract_candidate SET status='dup_skipped', decided_at=? WHERE id=?",
                    (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), r["id"]))
                store.db.commit()
            items.append({"id": r["id"], "ok": False, "reason": "dup",
                          "text": text[:56], "keep": keeper[:56]})
            continue
        if dry:
            items.append({"id": r["id"], "ok": True, "reason": "would-promote",
                          "text": text[:60], "kind": r.get("kind") or "fact"})
            continue
        res = store.remember(
            text, kind=(r.get("kind") or "fact"), scope=(r.get("scope") or "default"),
            source="extract", actor=actor,
            meta={"promoted_from": r["id"], "session_id": r.get("session_id") or "",
                  "quote": (r.get("quote") or "")[:200]},
            force=True,
        )
        mid = str(res.get("id") or "")
        created = bool(res.get("created", True))
        status = "promoted" if created else "merged"
        store.db.execute(
            "UPDATE extract_candidate SET status=?, decided_at=?, promoted_id=? WHERE id=?",
            (status, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), mid, r["id"]))
        store.db.commit()
        promoted += 1 if created else 0
        merged += 0 if created else 1
        items.append({"id": r["id"], "ok": True, "memory_id": mid,
                      "reason": status, "text": text[:60]})
    return {"promoted": promoted, "merged": merged, "skipped": skipped,
            "dup_skipped": dup_skipped, "items": items}


def _promote_dedupe_enabled(store) -> bool:
    try:
        pol = store.db.policy() or {}
        return bool(int(pol.get("extract.promote_dedupe", 1) or 0))
    except Exception:
        return True



def get_cursor(db, session_id: str) -> int:
    """这条会话已经抽到第几轮（0 = 没抽过）。表可能不在老库里，查不到就算 0。"""
    try:
        row = db.q("SELECT rows_done FROM extract_cursor WHERE session_id=?", (session_id,))
        return int(row[0]["rows_done"]) if row else 0
    except Exception:
        return 0


def set_cursor(db, session_id: str, rows_done: int, note: str = "") -> None:
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    db.execute("INSERT INTO extract_cursor(session_id,rows_done,updated_at,note) "
               "VALUES(?,?,?,?) ON CONFLICT(session_id) DO UPDATE SET "
               "rows_done=excluded.rows_done, updated_at=excluded.updated_at, note=excluded.note",
               (session_id, int(rows_done), now, note[:200]))
    db.commit()


def run_shadow(store, session_id: str, rows: list[dict], dry: bool = False,
               fu_floor: float = 0.45, fact_floor: float = 0.6,
               collect: list | None = None, judge: bool | None = None,
               window: int = 0, start: int = 0, advance_cursor: bool = False,
               dedupe: bool | None = None, deadline: float | None = None) -> dict:
    """跑一个会话：抽 → 打分 → 判 → 落 extract_candidate。返回统计。

    judge: None=看 policy.extract.utility_judge；True/False=本次强制开/关（核精度用）。
    window: >0 时分窗覆盖整段会话（policy.extract.window_turns，默认 0=只取最近 10 轮）。
    start: 断点续抽起点（只对 window>0 生效）；advance_cursor 为真时，成功后把水位
           推到本次真正抽完的位置（dry 不推——dry 是核精度用的，不该改状态）。
    deadline: 时间戳（time.time() 口径）。到点就在窗与窗之间停，返回 stopped=True，
           水位只推到已完成那些窗覆盖到的位置，剩下的下次接着抽。
    dedupe: None=看 policy.extract.semantic_dedupe；对同批 ADD 做一次模型级去重。
    """
    if window and window > 0:
        plan = _window_plan(rows, window=window, start=start)
    else:
        plan = [{"first": 0, "until": len(rows), "texts": [build_session_text(rows)]}]
    if window and window > 0 and start >= len(rows):
        return {"session": session_id, "skipped": "no_new", "cand": 0, "cand_raw": 0,
                "windows": 0, "add": 0, "noop": 0, "dropped": 0, "saved": 0,
                "start": start, "rows_done": len(rows)}
    if not plan or not any(w["texts"] for w in plan):
        return {"session": session_id, "skipped": "empty"}
    cands: list[dict] = []
    ms1 = 0
    done_w = 0
    for wi, w in enumerate(plan):
        # 预算检查放在两窗之间：一个窗是一次不可分割的模型调用，打断它等于白烧。
        # 所以最坏情况下，超出预算的量是"一个窗的耗时"（实测 30~90s），
        # 而不是原来的一整场（214 轮全量 15~20 分钟）。
        if deadline is not None and wi > 0 and time.time() > deadline:
            break
        for t in w["texts"]:
            c, meta1 = stage1(store.s, t)
            cands.extend(c)
            ms1 += meta1.get("ms") or 0
        done_w += 1
    stopped = done_w < len(plan)
    reached = plan[done_w - 1]["until"] if done_w else int(start)
    n_raw = len(cands)
    if done_w > 1:
        cands = merge_candidates(cands)
    scored = gate_scores(store, cands)
    verdicts = decide(store.s, scored) if scored else []

    stats = {"session": session_id, "cand": len(cands), "cand_raw": n_raw,
             "windows": done_w, "add": 0, "update": 0,
             "delete": 0, "noop": 0, "dropped": 0, "saved": 0, "unjudged": 0,
             "judge": 0, "judge_dropped": 0, "judge_unjudged": 0, "ms1": ms1,
             "dup_merged": 0, "start": start, "rows_done": reached,
             "stopped": stopped}
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    # ① 先把确定性闸门全算完（safe / 过程汇报 / 近重复 / 分数闸）
    acts = [finalize_action(v["action"], s["gates"], fu_floor=fu_floor, fact_floor=fact_floor)
            for s, v in zip(scored, verdicts)]

    # ② 再过第三段判官：只审 ADD（UPDATE 是在改已有条目，本批没有样本，不擅自动）
    if judge is None:
        judge = _judge_enabled(store)
    if judge and acts:
        idx = [i for i, a in enumerate(acts) if a == "ADD"]
        if idx:
            got = judge_utility(store.s, [scored[i]["cand"]["text"] for i in idx],
                                votes=_judge_votes(store))
            stats["judge"] = len(got)
            stats["judge_unjudged"] = len(idx) - len(got)
            for pos, (keep, why) in got.items():
                gi = idx[pos]
                scored[gi]["gates"]["utility_judge"] = {"keep": bool(keep), "why": why}
                if not keep:
                    acts[gi] = "NOOP"
                    verdicts[gi]["reason"] = ("judge_drop: " + (why or "")).strip()[:120]
                    stats["judge_dropped"] += 1

    # ③ 同批语义去重：只并 ADD（UPDATE 是在改已有条目，不擅自动）
    if dedupe is None:
        dedupe = _dedupe_enabled(store)
    if dedupe and acts:
        idx = [i for i, a in enumerate(acts) if a == "ADD"]
        if len(idx) > 1:
            got_dup = dedupe_semantic(store.s, [scored[i]["cand"]["text"] for i in idx],
                                      votes=_dedupe_votes(store))
            for pos, keep_pos in got_dup.items():
                gi, gk = idx[pos], idx[keep_pos]
                if acts[gi] != "ADD":
                    continue
                acts[gi] = "NOOP"
                keeper = scored[gk]["cand"]["text"]
                verdicts[gi]["reason"] = ("semantic_dup: 并入「%s」" % keeper[:28])
                stats["dup_merged"] += 1

    for s, v, action in zip(scored, verdicts, acts):
        g = s["gates"]
        cd = s["cand"]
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
            uj = g.get("utility_judge")
            print("  [%-9s] %s | fu=%.2f nov=%.2f fact=%.2f safe=%s%s%s%s | %s" % (
                action, cd["kind"], g["future_utility"], g["novelty"], g["factual"],
                g["safe"], (" pr=" + g["process_report"]) if g.get("process_report") else "",
                (" unjudged") if v.get("reason") == "unjudged" else "",
                (" judge=%s" % ("keep" if uj.get("keep") else "drop")) if uj else "",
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
    if advance_cursor and not dry:
        set_cursor(store.db, session_id, reached,
                   note=("stopped@%d win=%d start=%d cand=%d add=%d"
                         % (reached, window, start, stats["cand"], stats["add"])) if stopped
                   else ("win=%d start=%d cand=%d add=%d"
                         % (window, start, stats["cand"], stats["add"])))
    return stats


def _recent_sessions(db, n: int, owner_only: bool | None = None) -> list[str]:
    """最近活跃的会话。默认只取主人自己的话所在的会话。

    2026-12-12（第32层）：原来不分 talker，qq 群/私聊对象说话就把整个会话拉进来，
    实测一次群聊被抽出 32 条候选、2 条当场进库，内容是别人说的话——跨链泄露。
    开关 policy.extract.owner_only（默认 1），设 0 退回旧行为。
    """
    if owner_only is None:
        try:
            owner_only = float(db.policy().get("extract.owner_only", 1) or 0) > 0
        except Exception:
            owner_only = True
    where = "session_id IS NOT NULL AND session_id<>''"
    if owner_only:
        where += " AND talker='owner'"
    return [r["session_id"] for r in db.q(
        "SELECT session_id FROM short_talk WHERE " + where +
        " GROUP BY session_id ORDER BY max(ts) DESC LIMIT ?", (n,))]


def _session_rows(db, sid: str) -> list[dict]:
    # 2026-12-12（第32层续）：带上 talker。白板里 owner 与别人的话同表，
    # 只给 role 会让模型把 QQ 私聊里对方说的话也当成"用户提出"（已出过两次越界）。
    return [dict(r) for r in db.q(
        "SELECT role, content, ts, talker FROM short_talk WHERE session_id=? ORDER BY ts", (sid,))]


# 日任务收尾体检用的固定探针：问句稳定、金标唯一，6 条覆盖生活/技术两类。
# 每晚真写库之后跑一遍，只读不写（touch=False），秒级，用来盯"库有没有被写坏"。
# 这 6 条在 12-12 生产快照上都是 hit@1；掉一条就是信号，掉两条以上必须查。
NIGHTLY_PROBES = (
    ("装修预算表怎么做", "mem_4771f2cd552243df"),
    ("人体工学 书桌高度", "mem_4430bdce3ee7428e"),
    ("WorkBuddy 是什么", "mem_bdbaaba738d54ba6"),
    ("密码管理器打不开怎么办", "mem_16a370832cf34389"),
    ("孩子的数学作业有什么要求", "mem_93ba76a9ce0f4b8d"),
    ("墙面用什么材料更环保", "mem_cd6877c36f3a4414"),
)


def health_probe(store, *, k: int = 5) -> dict:
    """跑固定探针，返回 {n, hit1, hitk, miss}。任何异常都只跳过，不抛。"""
    hit1 = hitk = n = 0
    miss: list[str] = []
    search = getattr(store, "search", None)
    if not callable(search):
        return {"n": 0, "hit1": 0, "hitk": 0, "miss": [], "k": k, "skipped": "no search"}
    for q, mid in NIGHTLY_PROBES:
        try:
            res = search(q, k=k, touch=False)
        except TypeError:          # 老签名没有 touch
            try:
                res = search(q, k=k)
            except Exception:
                continue
        except Exception:
            continue
        ids = [str((r or {}).get("id") or "") for r in ((res or {}).get("results") or [])]
        ids = [x for x in ids if x]
        if not ids:
            # 空结果不算"跑过"（空库/新库不该报掉分），但要记进 miss，人工看得见。
            miss.append(q)
            continue
        n += 1
        if ids[0] == mid:
            hit1 += 1
        if mid in ids:
            hitk += 1
        else:
            miss.append(q)
    return {"n": n, "hit1": hit1, "hitk": hitk, "miss": miss[:3], "k": k}


def nightly(store, *, sessions: int = 5, out_dir: str = "", cap: int = 200,
            promote: bool = False, promote_limit: int | None = None,
            promote_daily_cap: int | None = None, use_cursor: bool | None = None,
            window: int | None = None) -> dict:
    """T34（2026-12-11）：日任务入口，供 scheduler 每天调一次。

    只跑 stage1+stage2 影子链：候选照旧进 `extract_candidate`，`dry=False` 也**不碰
    memory 表**（promote 仍是人工/闸门的事）。同时落一份 jsonl，给 T35 人工核
    precision 用——单次抽取的候选不成样本（T38：三次跑 Jaccard 0.05–0.09），
    攒几天连起来才有得比。

    `cap` 是防跑飞的硬闸：当天候选超过 cap 条就不再写库，只记 oplog。

    2026-12-12（T34 收尾）补两件事，都是"每晚跑"才暴露出来的：
    ① **水位**：原来每晚对最近 N 个会话**整场重抽**，第二晚把第一晚的活又干一遍，
       同一批事实再走一次判官和去重，纯烧调用。现在默认按 `extract_cursor` 只抽新增
       轮次（`use_cursor=None` 读 `policy.extract.nightly_cursor`，默认开）；追平的会话
       直接跳过，计入 `skipped_sessions`。
    ② **分窗**：整场当成一次模型调用，长会话会被预算/上下文静默截尾。水位只在分窗
       模式下生效（`start` 只对 `window>0` 有效），所以日任务固定分窗：优先
       `policy.extract.window_turns`，没配就用 12（与 T31 实测的一档一致）。
    """
    import os
    import time as _time

    if use_cursor is None:
        try:
            use_cursor = float(store.db.policy().get("extract.nightly_cursor", 1) or 0) > 0
        except Exception:
            use_cursor = True
    if window is None:
        try:
            window = int(float(store.db.policy().get("extract.window_turns", 12) or 12))
        except Exception:
            window = 0
    if window <= 0:
        # 兜底：日任务**不能**退成"只取最近 10 轮"，否则长会话大半内容没人见过。
        # 2026-12-13 起默认表已是 12，这条只在有人显式设 0 时生效。
        window = NIGHTLY_WINDOW

    sids = _recent_sessions(store.db, sessions)
    total = {"cand": 0, "add": 0, "update": 0, "noop": 0, "dropped": 0, "saved": 0,
             "unjudged": 0, "sessions": 0, "truncated": 0, "took_ms": 0,
             "skipped_sessions": 0, "new_turns": 0, "window": window,
             "cursor": bool(use_cursor)}
    t0 = _time.time()
    collect: list = []
    for sid in sids:
        rows = _session_rows(store.db, sid)
        if len(rows) < 3:
            continue
        start = get_cursor(store.db, sid) if use_cursor else 0
        if use_cursor and start >= len(rows):
            # 追平了：昨晚之后没有新轮次。不调模型、不动水位。
            total["skipped_sessions"] += 1
            continue
        total["sessions"] += 1
        if total["cand"] >= cap:
            total["truncated"] = 1
            break
        s = run_shadow(store, sid, rows, dry=False, collect=collect, window=window,
                       start=start, advance_cursor=use_cursor)
        total["new_turns"] += max(0, len(rows) - start)
        for k in ("cand", "add", "update", "noop", "dropped", "saved", "unjudged"):
            total[k] += s.get(k, 0) or 0
    total["took_ms"] = int((_time.time() - t0) * 1000)

    # 2026-12-12（T36 同批）：先把超期未认领的候选清掉，再谈晋升。
    # 顺序不能反：先晋升会把老积压当"值得记"写进库，而它们多半是过程碎屑。
    total["expire"] = expire_stale_pending(store)
    # 2026-12-12（T36 同批）：日任务原来只产候选、等人工晋升，于是「自动」止步于影子表。
    # promote=True 时才真写 memory，并且仍然过 batch_dedupe + 日配额两道闸；
    # 默认关，保持「调度器只产候选」的旧行为（单测与老库不受影响）。
    if promote:
        _pr = promote_pending(store, limit=promote_limit, dry=False, batch_dedupe=True,
                              daily_cap=promote_daily_cap, actor="scheduler") or {}
        total["promote"] = _pr
    total["took_all_ms"] = int((_time.time() - t0) * 1000)

    # 写库之后立刻体检：6 条固定探针只读不写，用来发现"这一晚把检索写坏了"。
    # 放在 promote 之后而不是之前——要看的是写库后的库，不是写之前的。
    total["probe"] = health_probe(store)
    _pr = total["probe"]
    if _pr.get("n") and _pr.get("hit1", 0) < _pr["n"] - 1:
        log.warning("nightly probe 掉分：hit1 %s/%s，未中 %s",
                    _pr.get("hit1"), _pr.get("n"), _pr.get("miss"))

    if out_dir and collect:
        try:
            os.makedirs(out_dir, exist_ok=True)
            day = _time.strftime("%Y%m%d")
            path = os.path.join(out_dir, "extract_%s_%s.jsonl"
                                % (day, _time.strftime("%H%M", _time.localtime(t0))))
            with open(path, "w", encoding="utf-8") as fh:
                for row in collect:
                    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            total["out"] = path
        except Exception as exc:  # 落盘失败不该拖垮抽取
            total["out_error"] = str(exc)[:200]

    # 2026-12-12：夜跑留痕升级。原来一晚跑完只在 oplog 里塞一个 dict，第二天要看
    # 「抽了多少 / 砍了多少 / 真进库几条」得手工翻。这里每跑一次追加一行汇总到
    # <data>/extract_nightly_stats.jsonl，`scripts/extract_stats.py` 直接出趋势表。
    total["stats"] = _append_nightly_stats(store, total)
    return total


def _nightly_stats_path(store) -> str:
    """汇总行的落脚处：优先 data_dir，退到 sqlite 文件同目录。"""
    import os

    base = ""
    st = getattr(store, "s", None)
    if st is not None:
        base = str(getattr(st, "data_dir", "") or "")
    if not base:
        base = os.path.dirname(str(getattr(getattr(store, "db", None), "path", "") or ""))
    return os.path.join(base, "extract_nightly_stats.jsonl") if base else ""


def _append_nightly_stats(store, total: dict) -> str:
    path = _nightly_stats_path(store)
    if not path:
        return ""
    row = {"at": time.strftime("%Y-%m-%dT%H:%M:%S")}
    for k in ("sessions", "cand", "add", "update", "noop", "dropped", "saved",
              "unjudged", "truncated", "took_ms", "took_all_ms",
              "skipped_sessions", "new_turns", "window", "cursor"):
        row[k] = total.get(k, 0)
    pr = total.get("promote") or {}
    if pr:
        row["promote"] = {k: pr.get(k, 0) for k in ("promoted", "merged", "skipped", "dup_skipped")}
        if pr.get("items") is not None:
            row["promote"]["items"] = len(pr.get("items") or [])
    pb = total.get("probe") or {}
    if pb:
        row["probe_n"] = pb.get("n", 0)
        row["probe_hit1"] = pb.get("hit1", 0)
        row["probe_hitk"] = pb.get("hitk", 0)
    try:
        import os

        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception as exc:  # 统计落不了盘不该影响跑批
        log.warning("nightly stats append failed: %s", exc)
        return ""
    return path


# ---------------------------------------------------------------- 第31层：写入即入队
def enqueue_extract(db, sids, client: str = "") -> int:
    """把刚写过白板的会话挂进抽取队列。毫秒级：只 upsert 一行，不调模型、不动白板。

    2026-12-12（第31层）。同一会话写多少条白板都只留一行，`last_at` 跟着最新一次
    写入走——消费侧要等它静默够久才动手，所以「同一段时间里连着说几句」只抽一次。
    新内容进来会把 `tries` 清零，避免上一轮偶发失败把这个会话永久判死。
    """
    now_s = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    n = 0
    for sid in sids or []:
        sid = str(sid or "")[:80]
        if not sid:
            continue
        try:
            db.execute(
                "INSERT INTO extract_queue(session_id, client, first_at, last_at)"
                " VALUES(?,?,?,?) "
                "ON CONFLICT(session_id) DO UPDATE SET last_at=excluded.last_at,"
                " client=CASE WHEN excluded.client<>'' THEN excluded.client"
                "              ELSE extract_queue.client END,"
                " tries=0",
                (sid, str(client or "")[:40], now_s, now_s),
            )
            n += 1
        except Exception as exc:
            log.warning("enqueue_extract %s failed: %s", sid, exc)
            break
    try:
        db.commit()
    except Exception:
        pass
    return n


def _queue_remove(db, sid: str, note: str = "") -> None:
    try:
        db.execute("DELETE FROM extract_queue WHERE session_id=?", (sid,))
        db.commit()
        if note and note != "done":
            db.oplog("extract_queue", sid, {"drop": note}, actor="queue")
    except Exception as exc:
        log.warning("queue remove %s failed: %s", sid, exc)


def _queue_note(db, sid: str, tries: int, note: str) -> None:
    now_s = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    try:
        db.execute("UPDATE extract_queue SET tries=?, note=?, last_at=? WHERE session_id=?",
                   (int(tries), str(note)[:200], now_s, sid))
        db.commit()
    except Exception as exc:
        log.warning("queue note %s failed: %s", sid, exc)


def consume_queue_once(store, *, limit: int = 3, quiet_sec: float = 45.0,
                       promote: bool = False, promote_limit: int = 5,
                       promote_daily_cap: int | None = None,
                       window: int | None = None) -> dict:
    """消费一轮抽取队列：只抽「静默超过 quiet_sec」的会话，按水位取增量，抽完删行。

    为什么要静默窗：一句话刚说完就抽，模型只看得到半句，结论会被后一句推翻；
    45 秒是实测里「一段话说完」的常见间隔。真要更短就把 policy
    `extract.queue_quiet_sec` 调小，代价是抽出来的东西更容易是半成品。
    """
    db = store.db
    res = {"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "sessions": 0, "skipped": 0,
           "failed": 0, "removed": 0, "cand": 0, "add": 0, "saved": 0, "promote": {}}
    # 2026-12-14：冷却期里连队都不用查。消费线程 15 秒一拍，每拍都进循环只会
    # 每行各撞一次同一个闸——线上实测就是这样每分钟刷 4 行 INFO、外加一次 DB 查询。
    # 提前退出：不进循环、不查表、不打网络，日志压到 debug。
    left = rl_remaining()
    if left > 0:
        res["rate_limited"] = "cooldown %.0fs" % left
        log.debug("queue 冷却中，本轮跳过（还要 %.0f 秒）", left)
        return res
    cutoff = time.strftime("%Y-%m-%dT%H:%M:%SZ",
                           time.gmtime(time.time() - max(0.0, float(quiet_sec))))
    try:
        rows = db.q("SELECT session_id, tries FROM extract_queue "
                    "WHERE last_at<=? ORDER BY last_at LIMIT ?",
                    (cutoff, max(1, int(limit))))
    except Exception as exc:
        res["error"] = str(exc)[:160]
        return res
    if window is None:
        try:
            window = int(float(db.policy().get("extract.window_turns", 12) or 12))
        except Exception:
            window = 0
    if window <= 0:
        window = NIGHTLY_WINDOW
    for r in rows:
        sid = str(r["session_id"] or "")
        if not sid:
            continue
        tries = int(r["tries"] or 0)
        try:
            srows = _session_rows(db, sid)
            if len(srows) < 3:
                _queue_remove(db, sid, "too-short")
                res["skipped"] += 1
                res["removed"] += 1
                continue
            start = get_cursor(db, sid)
            if start >= len(srows):
                _queue_remove(db, sid, "no-new")
                res["skipped"] += 1
                res["removed"] += 1
                continue
            res["sessions"] += 1
            s = run_shadow(store, sid, srows, dry=False, window=window,
                           start=start, advance_cursor=True)
            for k in ("cand", "add", "saved"):
                res[k] += s.get(k, 0) or 0
            _queue_remove(db, sid, "done")
            res["removed"] += 1
        except RateLimited as exc:
            # 2026-12-14：限流不是"这个会话失败"。原来会 tries+1，连中 5 次就把队列行删了，
            # 那几段对话的抽取就直接丢掉。这里停在批次层面：这一行原样留着（tries 不动），
            # 水位没推进，下一轮冷却过了自然会重来。
            res["rate_limited"] = str(exc)[:120]
            log.info("queue 遇到模型限流，本轮先停（会话 %s 原样留队）：%s", sid, exc)
            break
        except Exception as exc:
            tries += 1
            res["failed"] += 1
            if tries >= 5:
                # 连败 5 次就放弃这个会话，不再每轮烧一次模型；水位没推进，
                # 夜跑按最近会话还能把它捡回来，不是永久丢话。
                _queue_remove(db, sid, "failed-after-5:" + str(exc)[:80])
                res["removed"] += 1
                log.warning("queue %s dropped after %s tries: %s", sid, tries, exc)
            else:
                _queue_note(db, sid, tries, str(exc)[:160])
                log.warning("queue %s failed(%s/5): %s", sid, tries, exc)
    if promote and (res["sessions"] or res["cand"]):
        try:
            res["promote"] = promote_pending(store, limit=promote_limit, dry=False,
                                             batch_dedupe=True,
                                             daily_cap=promote_daily_cap,
                                             actor="queue") or {}
        except Exception as exc:
            res["promote_error"] = str(exc)[:160]
            log.warning("queue promote failed: %s", exc)
    return res


def main() -> int:
    import argparse

    from . import store as store_mod

    ap = argparse.ArgumentParser()
    ap.add_argument("--sessions", type=int, default=3)
    ap.add_argument("--session", default="")
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--out", default="", help="逐条候选落 jsonl（人工核 precision 用）")
    ap.add_argument("--judge", dest="judge", action="store_true", default=None,
                    help="本次强制开「还有用吗」判官（默认看 policy.extract.utility_judge）")
    ap.add_argument("--no-judge", dest="judge", action="store_false",
                    help="本次强制关判官")
    ap.add_argument("--dedupe", dest="dedupe", action="store_true", default=None,
                    help="本次强制开同批语义去重（默认看 policy.extract.semantic_dedupe）")
    ap.add_argument("--no-dedupe", dest="dedupe", action="store_false",
                    help="本次强制关同批语义去重")
    ap.add_argument("--window", type=int, default=None,
                    help="分窗抽取的每窗轮数（0=只取最近 10 轮；默认看 policy.extract.window_turns）")
    ap.add_argument("--cursor", action="store_true",
                    help="断点续抽：按 extract_cursor 水位只抽新增轮次，成功后推进水位（dry 不推）")
    ap.add_argument("--reset-cursor", action="store_true", help="把本次会话的水位清零")
    ap.add_argument("--promote", action="store_true",
                    help="只做晋升：列出待审 ADD 会写成什么（不动库）")
    ap.add_argument("--promote-write", action="store_true",
                    help="真的把待审 ADD 写成记忆（不可逆；默认只列清单）")
    ap.add_argument("--promote-limit", type=int, default=None, help="本次最多晋升几条")
    ap.add_argument("--promote-cap", type=int, default=None,
                    help="临时覆盖日配额（policy.extract.promote_daily_cap）；0=不限")
    a = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    st = store_mod.MemoryStore(store_mod.Settings.from_env())
    if a.promote or a.promote_write:
        res = promote_pending(st, limit=a.promote_limit, dry=not a.promote_write,
                              session_id=a.session, daily_cap=a.promote_cap)
        if res.get("note"):
            print("\n晋升未执行：%s" % res["note"])
        print("\n晋升%s：写入 %d 条、并入已有 %d 条、重复跳过 %d 条、正文太短 %d 条"
              % ("（dry）" if not a.promote_write else "", res["promoted"], res["merged"],
                 res["dup_skipped"], res["skipped"]))
        for it in res["items"]:
            print("  [%s] %s | %s" % ("ok" if it.get("ok") else "skip",
                                      it.get("memory_id") or it.get("reason"),
                                      it.get("text", "")[:56]))
            if it.get("reason") == "dup":
                print("        并入：%s" % it.get("keep", ""))
        return 0
    sids = [a.session] if a.session else _recent_sessions(st.db, a.sessions)
    total = {"cand": 0, "add": 0, "update": 0, "noop": 0, "dropped": 0, "saved": 0,
             "unjudged": 0}
    collect: list = []
    for sid in sids:
        rows = _session_rows(st.db, sid)
        if len(rows) < 3:
            print("%-16s 轮数 %d，跳过" % (sid[:16], len(rows)))
            continue
        start = get_cursor(st.db, sid) if a.cursor else 0
        if a.reset_cursor:
            set_cursor(st.db, sid, 0, note="reset by CLI")
            start = 0
        s = run_shadow(st, sid, rows, dry=a.dry, collect=collect, judge=a.judge,
                       window=(a.window if a.window is not None else _window_turns(st)),
                       start=start, advance_cursor=a.cursor, dedupe=a.dedupe)
        if s.get("skipped") == "no_new":
            print("%-16s 轮数=%-3d 水位=%d，没有新增轮次，跳过" % (sid[:16], len(rows), start))
            continue
        print("%-16s 轮数=%-3d 自第%-3d轮 窗=%-2d 候选=%-3d(并前 %d) ADD=%-2d NOOP=%-2d(未判 %d) "
              "DROP=%-2d 判官留 %d/%d(漏答 %d) 并重 %d %sms"
              % (sid[:16], len(rows), start + 1, s.get("windows", 1), s.get("cand", 0),
                 s.get("cand_raw", s.get("cand", 0)), s.get("add", 0), s.get("noop", 0),
                 s.get("unjudged", 0), s.get("dropped", 0),
                 s.get("judge", 0) - s.get("judge_dropped", 0), s.get("judge", 0),
                 s.get("judge_unjudged", 0), s.get("dup_merged", 0), s.get("ms1")))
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