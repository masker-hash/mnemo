"""缺席判定：让记忆库敢说「这条我没有」。

为什么要有它
------------
`/v1/search` 天生返回前 k 条，所以「库里没有」永远表现为「有几条不太像」，
调用方只能自己猜。评测侧量过：假题第一条余弦中位 0.474、真题 0.602，
用一条固定门槛（0.515）去卡，假题拦 9/14、真题误伤 4/82 —— 分数本身分不开，
而且同一套阈值搬到一万五千条的真库上误标 37%（记忆 mem_ff79664825354de0），
说明**绝对分不可迁移**，不能拿它当唯一裁决。

两段判定
--------
段 1（确定性、默认零模型调用）：只做筛子，不做裁判。
    · 第一条余弦低于 `absent.hard_sim`（默认 0.45）→ 直接判缺席。
      96 道实测这一段在真题上 0 误伤（假题拒 6/14），是白捡的。
    · 第一条余弦高于 `absent.gray_hi`（默认 0.62）→ 直接判在场，不调模型。
    · 中间是灰区 → 交给段 2。灰区必须由模型裁决，因为分数在同一区段里真假混杂
      （真题 A06 0.453 与假题 N06 0.612 挨着）。

段 2（大模型复核，只在灰区调用）：把 top3 的标题和 260 字摘要给判官模型，
    问「这三段内容能不能回答这个问题」，只允许 full / partial / absent 三档。
    96 道实测：判 absent → 假题拒 13/14、真题误拒 4/82，两个方向都优于固定门槛。
    片段加长到 700 字反而变差（真题误拒 4→6），所以默认 260 字、3 条。
    partial 不当拒答，只当软信号（真题里 16~18 道是 partial，拒了就成灾难）。

模式（policy 键 `absent_mode`）
    · 0 = 关（与旧行为逐字一致）
    · 1 = 影子：跑判定、把结论写进注入结果的 `absent` 字段，但不动注入内容，
          用来在真库上先观察真实分布（默认值）
    · 2 = 开：判缺席就把注入清空，并在 render 里明确告诉调用方「库里没有」

为什么默认影子而不是直接开：判缺席会让注入变空，是产品行为，不是评测口径；
先跑影子拿到真库上的假阳率，再由人决定翻不翻。翻的时候只改一个键。
"""
from __future__ import annotations

import json
import logging
import re
import socket
import time
import urllib.request

log = logging.getLogger("mnemo.absent")

_SYSTEM = "你只判断片段能否回答问题，只输出 JSON。"

# 提示词口径（用 96 道题量过：260 字 × 3 条时 假题拒 13/14、真题误拒 4/82）
_PROMPT = """问题：{q}

记忆库检索到的三段内容：
{snips}

这三段内容能不能回答上面的问题？只输出 JSON：{{"verdict":"full|partial|absent"}}
- full：问的那件事就在片段里，能直接答出来。
- partial：只答得上一部分，关键细节（名字/型号/时间/数字）缺。
- absent：片段讲的是同主题的别的事，答不了这个问题。
"""

SNIP_N = 3          # 给模型看几条
SNIP_CHARS = 260    # 每条留多少字（加长到 700 反而更差，实测见模块开头）
HARD_SIM = 0.45     # 段 1 直判缺席
GRAY_HI = 0.62      # 段 1 直判在场

# 复核结果的进程内缓存：同一句话在灰区里问第二遍不必再花 2 秒。
# 键是「问句 + 前三条 id」，命中要求两样都没变，所以库内容一动就自然失效。
# 实测灰区一次复核 1.7~2.9 秒（96 道 150 秒），重复问同一句的场景（多轮追问）不该重复付。
_CACHE: dict[str, tuple[float, dict]] = {}
_CACHE_MAX = 300


def _pol(store) -> dict:
    try:
        return store.db.policy() or {}
    except Exception:
        return {}


def snippet_lines(results, n: int = SNIP_N, chars: int = SNIP_CHARS) -> str:
    out = []
    for i, r in enumerate(results[:n], 1):
        title = str(r.get("title") or "")[:40]
        body = str(r.get("content") or r.get("body") or "").replace("\n", " ")[:chars]
        out.append("%d) %s｜%s" % (i, title, body))
    return "\n".join(out)


def review(store, query: str, results, policy: dict | None = None) -> dict | None:
    """段 2：大模型复核。任何异常返回 None（保守：不判缺席，宁可多给一条）。"""
    pol = policy if policy is not None else _pol(store)
    s = getattr(store, "s", None)
    url = (getattr(s, "llm_url", "") or "").rstrip("/")
    model = (str(pol.get("absent.model") or "").strip()
             or str(pol.get("judge.model") or "").strip()
             or getattr(s, "llm_model", "") or "")
    if not url or not model:
        return {"verdict": "skip", "why": "absent-model-not-configured"}
    payload = {
        "model": model,
        "temperature": 0,
        "max_tokens": 40,
        "messages": [
            {"role": "system", "content": _SYSTEM},
            {"role": "user", "content": _PROMPT.format(q=query, snips=snippet_lines(results))},
        ],
    }
    try:
        timeout_ms = int(pol.get("absent.timeout_ms") or 0) or int(pol.get("judge.timeout_ms") or 0) \
            or int(getattr(s, "judge_timeout_ms", 6000) or 6000)
    except Exception:
        timeout_ms = 6000
    req = urllib.request.Request(
        url + "/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + (getattr(s, "llm_key", "") or "")},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=max(0.3, timeout_ms / 1000.0)) as resp:
            body = json.loads(resp.read().decode("utf-8", "replace"))
        text = (body.get("choices") or [{}])[0].get("message", {}).get("content", "") or ""
        m = re.search(r"\{.*?\}", text, re.S)
        v = str((json.loads(m.group(0)) if m else {}).get("verdict", "")).strip().lower()
        if v not in ("full", "partial", "absent"):
            return {"verdict": "skip", "why": "low_conf"}
        return {"verdict": v, "model": model}
    except (socket.timeout, TimeoutError):
        return {"verdict": "skip", "why": "timeout"}
    except Exception as exc:
        log.info("absent review skipped (%s)", exc)
        return {"verdict": "skip", "why": "error:" + type(exc).__name__}


def evaluate(store, query: str, results, policy: dict | None = None) -> dict:
    """两段判定，返回 {verdict, stage, sim, why?}；verdict ∈ absent/partial/present/skip。"""
    pol = policy if policy is not None else _pol(store)
    sims = [float(r.get("sim") or 0) for r in (results or [])]
    top = max(sims) if sims else 0.0
    try:
        hard = float(pol.get("absent.hard_sim", HARD_SIM) or HARD_SIM)
    except (TypeError, ValueError):
        hard = HARD_SIM
    try:
        hi = float(pol.get("absent.gray_hi", GRAY_HI) or GRAY_HI)
    except (TypeError, ValueError):
        hi = GRAY_HI
    if not results:
        return {"verdict": "absent", "stage": 1, "sim": 0.0, "why": "库内没有候选"}
    if top >= hi:
        return {"verdict": "present", "stage": 1, "sim": round(top, 3), "why": "分数够高"}
    if top < hard:
        return {"verdict": "absent", "stage": 1, "sim": round(top, 3),
                "why": "第一条余弦 %.3f < %.2f" % (top, hard)}
    # 灰区：`absent.stage2=0` 时可以整段关掉模型复核，只留段 1 的两端直判。
    # 这是给"一分钱不想花、也不要 2 秒延迟"的场合留的口子：测得假题拒 6/14、真题误拒 0/82。
    if not int(pol.get("absent.stage2", 1) or 0):
        return {"verdict": "present", "stage": 1, "sim": round(top, 3), "why": "灰区不复核（absent.stage2=0）"}
    # 灰区：先看缓存，再调模型
    try:
        ttl = float(pol.get("absent.cache_ttl", 600) or 0)
    except (TypeError, ValueError):
        ttl = 600.0
    key = "%s|%s" % (query, ",".join(str(r.get("id") or "") for r in results[:SNIP_N]))
    if ttl > 0:
        hit = _CACHE.get(key)
        if hit and (time.time() - hit[0]) < ttl:
            cached = dict(hit[1])
            cached["cached"] = True
            return cached
    r = review(store, query, results, pol) or {}
    r.update({"stage": 2, "sim": round(top, 3), "gray": [round(hard, 3), round(hi, 3)]})
    r.setdefault("why", "复核:" + str(r.get("verdict")))
    if ttl > 0:
        if len(_CACHE) >= _CACHE_MAX:
            _CACHE.clear()
        _CACHE[key] = (time.time(), dict(r))
    return r
