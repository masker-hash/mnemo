# -*- coding: utf-8 -*-
"""单条内容超过 16 KB 就挡在上下文窗口外（2026-12-13，0.6.58）。

**从哪里来的**：mksglu/context-mode 的第一个参数——「读文件超过 16 KB 就拦下，改走外置索引」。
我们已经在 0.6.57 抄了它的第二个参数（2,048 B 状态块 + `ctx_resume(seq)` 续取，见 `resume.py`），
这一版补第一个。

**我们的对应物不是文件，是「一条记忆的正文」**：
`doc_chunk` 平均几百字，但长文分块、聚合条、画像长卡动辄上万字；
`memory_get` 一取就整段倒进上下文，两万字的卡片倒进去，比不知道它更糟
（模型读不完、还想接着读，一轮就把窗口烧掉）。

**做法**（只改「回给模型的那一份」，库里一个字不动）

1. 正文 UTF-8 字节数 ≤ `ctx.gate_bytes`（默认 16,384）→ 原样返回，行为与旧版完全一致；
2. 超过 → 只回前 `ctx.head_bytes`（默认 1,024）字节 + 一行指针：
   全文多少字节、用 `memory_resume(id=..., offset=...)` 或 `GET /v1/ctx/<mid>?offset=` 续取，
   单次续取上限仍是 `resume.row_cap`（2,048 字节），给 `next_offset` 翻页；
3. `ctx.on=0` 是彻底关掉的总闸（回滚只需这一个键）。

**为什么不影响尺子**：这条路只在 MCP / HTTP 的「取全文」出口上，`/v1/search`、注入、
写入、判分一条都没动。检索尺子测的是 search，不经过这里。
"""
from __future__ import annotations

from typing import Any

from .resume import _b

GATE_DEFAULT = 16384
HEAD_DEFAULT = 1024


def _cut(text: str, cap: int) -> str:
    """按字节取**精确前缀**，不补省略号、不切半个汉字。

    为什么不复用 resume._fit：那个会补「…」，而这里补了就会让
    「首段 + 续页」拼不回原文（多一个省略号），也破坏「开头就是原文开头」这一点。
    截断这件事由后面那行指针负责说明。
    """
    raw = (text or "").encode("utf-8")
    if len(raw) <= cap:
        return text or ""
    chunk = raw[:cap]
    while chunk:
        try:
            return chunk.decode("utf-8")
        except UnicodeDecodeError:
            chunk = chunk[:-1]
    return ""


def _int(pol: dict[str, Any], key: str, default: int) -> int:
    try:
        v = int(pol.get(key, default))
    except (TypeError, ValueError):
        return default
    return v if v > 0 else default


def cfg(store) -> dict[str, Any]:
    """读策略：开关、阈值、首段字节。策略读不到就按默认值走，绝不因为读策略失败而不拦。"""
    try:
        pol = store.db.policy() or {}
    except Exception:
        pol = {}
    on = pol.get("ctx.on", 1)
    try:
        on = bool(int(on))
    except (TypeError, ValueError):
        on = str(on).strip().lower() not in ("0", "false", "off", "no", "")
    return {
        "on": on,
        "gate_bytes": _int(pol, "ctx.gate_bytes", GATE_DEFAULT),
        "head_bytes": _int(pol, "ctx.head_bytes", HEAD_DEFAULT),
    }


def need_gate(text: str, *, gate_bytes: int = GATE_DEFAULT) -> bool:
    """要不要拦。纯函数，单测直接打这一层。"""
    return _b(text) > int(gate_bytes)


def pointer(mid: str, total_bytes: int, head_bytes: int) -> str:
    """给模型看的那行指针。刻意写死两种取法，模型认哪个都能接上。"""
    return (
        "\n…【这条被拦下了，只给了开头 %s】全文 %s（%d 字节）。"
        "要继续看用 memory_resume(id=\"%s\", offset=%d)，"
        "单次最多 2 KB 并给 next_offset；HTTP 侧是 GET /v1/ctx/%s?offset=%d。"
        "别整段要，按需续取。"
    ) % (_kb(head_bytes), _kb(total_bytes), total_bytes, mid, head_bytes, mid, head_bytes)


def _kb(n: int) -> str:
    if n >= 1024 * 1024:
        return "%.1f MB" % (n / 1048576.0)
    return "%.1f KB" % (n / 1024.0)


def gate_text(text: str, *, mid: str, head_bytes: int = HEAD_DEFAULT,
              gate_bytes: int = GATE_DEFAULT) -> tuple[str, dict[str, Any]]:
    """把一条正文裁成「首段 + 指针」，返回 (新文本, 说明)。未超限时原样返回。"""
    total = _b(text)
    head = _cut(text, int(head_bytes))
    head_n = _b(head)
    line = pointer(mid, total, head_n)
    note = {
        "gated": True,
        "total_bytes": total,
        "head_bytes": head_n,
        "next_offset": head_n,
        "resume": "memory_resume(id=%s, offset=%d)" % (mid, head_n),
    }
    return head + line, note


def apply(store, item: dict[str, Any], *, mid_key: str = "id",
          text_key: str = "content") -> bool:
    """就地拦一条。返回 True 表示这条被拦了。字段名不对 / 没有正文 → 不动，返回 False。"""
    conf = cfg(store)
    if not conf["on"]:
        return False
    if not isinstance(item, dict):
        return False
    text = item.get(text_key)
    if not isinstance(text, str) or not text:
        return False
    if not need_gate(text, gate_bytes=conf["gate_bytes"]):
        return False
    mid = str(item.get(mid_key) or "")
    if not mid:
        return False
    new_text, note = gate_text(text, mid=mid, head_bytes=conf["head_bytes"],
                               gate_bytes=conf["gate_bytes"])
    item[text_key] = new_text
    item.update(note)
    return True


def apply_all(store, items, *, mid_key: str = "id", text_key: str = "content") -> int:
    """批量拦，返回被拦条数。"""
    n = 0
    for it in items or []:
        if apply(store, it, mid_key=mid_key, text_key=text_key):
            n += 1
    return n
