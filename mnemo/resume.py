# -*- coding: utf-8 -*-
"""压缩后回吐的「状态块」+ 按序号取回（2026-12-13，0.6.57）。

**从哪里来的**：mksglu/context-mode 的两个参数。它把「工具的完整输出」挡在上下文窗口外，
只回一个小回执；上下文被宿主压缩之后，只给模型一块 STATE_BUDGET（2,048 B）的状态块，
块里每一行长内容都只是一个 `ctx_resume(seq)` 指针，单次取回上限 RESUME_CAP（2,048 B）。

**为什么我们要抄这一手**：我们没有「文件读取撑爆窗口」的问题（注入有 600~900 字预算、
条目有分块），我们缺的是**压缩之后那一下**。豆包那边压缩掉历史之后，我们目前只能靠
「开场包 10 条」（`-Mode open`）重建现场——那是个固定的清单，不是状态块：
不知道停在哪、不知道还有几件事没收、也拿不回被压掉的那条原文。

**这里给的三件东西（都是只读，不改任何既有行为）**

1. `build_block()`：产出一块**字节数封顶**的状态块（默认 2,048 B），按优先级选料：
   铁律/决策（importance 高的在前）→ 近 24 小时写入的结论 → 白板最后一句主人原话 →
   三个「还没收的事」的计数（inbox / 冲突 / 日程）。块里每行带 `#seq`。
2. 块 id + seq → 原文：`fetch_row()`。块是临时的（进程内缓存，`resume.ttl_s` 秒），
   seq 只在那一块里有效——这点和 context-mode 一样，指针不追求跨天稳定。
3. 单条取回也封顶（`resume.row_cap`，默认 2,048 B），超了给 `next_offset` 续页，
   不把一条两万字的记忆整段倒进上下文。

**默认是关的吗**：不需要开关。它不挂在任何既有链路上——不调 `/v1/resume` 就完全不存在，
注入、检索、写入一个字都没变。策略键只决定块多大、留多久。
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import OrderedDict
from typing import Any

# 只放「一眼要认出来」的 kind：铁律、拍板、踩坑结论。
_PIN_KINDS = ("rule", "decision", "lesson")
# 块里每行标题的字节上限（再长就砍，正文在原文里）
_TITLE_CAP = 56
# 缓存多少个块（一次会话最多几十次 resume）
_CACHE_MAX = 64

_cache: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
_cache_lock = threading.Lock()


def _b(text: str) -> int:
    """UTF-8 字节数。块预算按字节算，不按字符算——中文一个字 3 字节，按字符算会超三倍。"""
    return len((text or "").encode("utf-8"))


def _fit(text: str, cap: int) -> str:
    """把字符串裁到 cap 字节以内，末尾补省略号（省略号本身也算进 cap）。"""
    text = text or ""
    if _b(text) <= cap:
        return text
    tail = "…"
    room = cap - _b(tail)
    if room <= 0:
        return tail
    out = []
    used = 0
    for ch in text:
        n = _b(ch)
        if used + n > room:
            break
        out.append(ch)
        used += n
    return "".join(out) + tail


def _one_line(text: str, cap: int) -> str:
    """压成一行：空白折叠 + 按字节裁。"""
    return _fit(" ".join((text or "").split()), cap)


def _pol(store) -> dict[str, Any]:
    try:
        return store.db.policy() or {}
    except Exception:
        return {}


def _num(pol: dict[str, Any], key: str, default: int) -> int:
    try:
        v = int(pol.get(key, default))
    except Exception:
        return default
    return v if v > 0 else default


def _count(store, sql: str, params: tuple = ()) -> int:
    try:
        rows = store.db.q(sql, params)
        return int(rows[0][0]) if rows else 0
    except Exception:
        return -1


def _pick_rows(store, *, max_rows: int) -> list[dict[str, Any]]:
    """选料。顺序即优先级：铁律/决策在前，近一天的结论在后。"""
    picked: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(rows, tag: str) -> None:
        for r in rows:
            mid = r["id"]
            if mid in seen or len(picked) >= max_rows:
                continue
            seen.add(mid)
            picked.append({
                "id": mid,
                "tag": tag,
                "kind": r["kind"],
                "title": (r["title"] or "").strip(),
                "importance": float(r["importance"] or 0),
            })

    try:
        hard = store.db.q(
            "SELECT id, kind, title, importance FROM memory "
            "WHERE state='active' AND kind IN (%s) AND importance >= 0.55 "
            "ORDER BY importance DESC, created_at DESC LIMIT ?" % ",".join("?" * len(_PIN_KINDS)),
            (*_PIN_KINDS, max_rows),
        )
        add(hard, "定")
    except Exception:
        pass

    try:
        since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 24 * 3600))
        fresh = store.db.q(
            "SELECT id, kind, title, importance FROM memory "
            "WHERE state='active' AND created_at >= ? "
            "ORDER BY created_at DESC LIMIT ?",
            (since, max_rows),
        )
        add(fresh, "新")
    except Exception:
        pass

    return picked


def _board_line(store) -> str:
    """白板最后一句主人原话——压缩之后最容易丢的就是「刚刚聊到哪」。

    时间必须换成北京时间再写进块：库里存的是裸 UTC，直接切字符会出现「白板 08:00」
    而主人本地是 16:00 的错位（2026-12-13 白板时间早 8 小时那次就是这么来的）。
    """
    try:
        rows = store.db.q(
            "SELECT ts, content FROM short_talk WHERE role='user' ORDER BY id DESC LIMIT 1"
        )
        if not rows:
            return ""
        ts, content = rows[0][0] or "", rows[0][1] or ""
        clock = _bj_clock(ts)
        return "白板 %s 主人：%s" % (clock, _one_line(content, 90))
    except Exception:
        return ""


def _bj_clock(ts: str) -> str:
    """裸 UTC → 北京时间 HH:MM；解析不了就原样返回前 16 字。"""
    raw = str(ts or "").strip().replace("Z", "+00:00")
    if not raw:
        return ""
    try:
        import datetime as _dt
        d = _dt.datetime.fromisoformat(raw)
        if d.tzinfo is None:
            d = d.replace(tzinfo=_dt.timezone.utc)
        return d.astimezone(_dt.timezone(_dt.timedelta(hours=8))).strftime("%H:%M")
    except Exception:
        return raw[:16]


def build_block(store, *, budget: int | None = None, max_rows: int | None = None,
                subject: str = "") -> dict[str, Any]:
    """产出一个不超预算的状态块，并登记 seq → 记忆 id 的映射。"""
    pol = _pol(store)
    budget = int(budget) if budget else _num(pol, "resume.budget", 2048)
    max_rows = int(max_rows) if max_rows else _num(pol, "resume.max_rows", 12)

    rows = _pick_rows(store, max_rows=max_rows)
    inbox_n = _count(store, "SELECT COUNT(*) FROM inbox WHERE status='pending'")
    conflict_n = _count(store, "SELECT COUNT(*) FROM conflict WHERE status='pending'")

    try:
        stats = store.stats() or {}
        active = (stats.get("counts") or {}).get("active", "")
    except Exception:
        active = ""

    head = "【记忆库状态块】%s v%s%s" % (
        time.strftime("%Y-%m-%d %H:%M"),
        _ver(),
        (" active=%s" % active) if active != "" else "",
    )
    tail = "没收：待审 inbox %d · 冲突 %d｜取全文 memory_resume(seq) 或 GET /v1/resume/<blk>/<seq>" % (
        inbox_n if inbox_n >= 0 else 0,
        conflict_n if conflict_n >= 0 else 0,
    )

    # 组装：头 + 行 + 白板 + 尾。超预算就从最后一行开始砍。
    def render(use_rows: list[dict[str, Any]], with_board: bool) -> str:
        parts = [head]
        for i, r in enumerate(use_rows, 1):
            label = r["title"] or r["id"]
            parts.append("#%d %s %s %s" % (i, r["tag"], r["id"], _one_line(label, _TITLE_CAP)))
        if with_board:
            b = _board_line(store)
            if b:
                parts.append(_one_line(b, 120))
        parts.append(tail)
        return "\n".join(parts)

    use_rows = list(rows)
    with_board = True
    block = render(use_rows, with_board)
    while _b(block) > budget and use_rows:
        use_rows.pop()
        block = render(use_rows, with_board)
    if _b(block) > budget and with_board:
        with_board = False
        block = render(use_rows, with_board)
    if _b(block) > budget:  # 极端情况（预算设得极小）：硬裁，但保留 seq 映射
        block = _fit(block, budget)

    block_id = "blk" + hashlib.sha1(("%s|%s|%s" % (time.time(), active, len(use_rows))).encode()).hexdigest()[:10]
    ttl = _num(pol, "resume.ttl_s", 3600)
    entry = {
        "block_id": block_id,
        "ts": time.time(),
        "ttl_s": ttl,
        "subject": subject,
        "rows": [{"seq": i, "id": r["id"], "title": r["title"], "tag": r["tag"]} for i, r in enumerate(use_rows, 1)],
    }
    with _cache_lock:
        _cache[block_id] = entry
        _cache.move_to_end(block_id)
        while len(_cache) > _CACHE_MAX:
            _cache.popitem(last=False)

    return {
        "block_id": block_id,
        "block": block,
        "bytes": _b(block),
        "budget": budget,
        "rows": entry["rows"],
        "more": "块里只有标题；原文用 memory_resume(block_id, seq) 取，单条上限见 resume.row_cap",
        "ttl_s": ttl,
    }


def fetch_row(store, block_id: str, seq: int, *, offset: int = 0) -> dict[str, Any]:
    """按 (block_id, seq) 取回一条原文；单次返回不超过 resume.row_cap 字节。"""
    pol = _pol(store)
    cap = _num(pol, "resume.row_cap", 2048)
    with _cache_lock:
        entry = _cache.get(block_id)
    if not entry:
        raise KeyError("块已过期或不存在：先 GET /v1/resume 拿新块（块只活 %s 秒）" % _num(pol, "resume.ttl_s", 3600))
    if time.time() - entry["ts"] > entry["ttl_s"]:
        raise KeyError("块已过期（%s 秒）" % entry["ttl_s"])
    row = next((r for r in entry["rows"] if int(r["seq"]) == int(seq)), None)
    if not row:
        raise KeyError("seq 越界：这一块只有 1~%d" % len(entry["rows"]))

    mem = store.get(row["id"], touch=False) or {}
    content = mem.get("content") or ""
    offset = max(0, int(offset))
    body = content.encode("utf-8")[offset:]
    chunk = body[:cap]
    # 不要在 UTF-8 多字节字符中间截断
    while chunk:
        try:
            text = chunk.decode("utf-8")
            break
        except UnicodeDecodeError:
            chunk = chunk[:-1]
    else:
        text = ""
    total = _b(content)
    nxt = offset + len(chunk)
    return {
        "block_id": block_id,
        "seq": int(seq),
        "id": row["id"],
        "title": mem.get("title") or row["title"],
        "kind": mem.get("kind", ""),
        "state": mem.get("state", ""),
        "text": text,
        "bytes": len(chunk),
        "total_bytes": total,
        "offset": offset,
        "next_offset": nxt if nxt < total else None,
    }


def fetch_by_id(store, mid: str, *, offset: int = 0, cap: int | None = None) -> dict[str, Any]:
    """按**记忆 id** 取回一段原文（2026-12-13，0.6.58）。

    和 `fetch_row` 的区别：`fetch_row` 的指针活在进程内存里，块一过期就没了；
    这里的指针就是记忆 id 本身——永久有效，所以适合「16 KB 闸门」那种
    随时可能被翻回去的长正文（`ctxgate` 只给开头，剩下的靠这个按需续取）。
    单次同样封顶 `resume.row_cap`，超了给 `next_offset`。
    """
    pol = _pol(store)
    cap = int(cap) if cap else _num(pol, "resume.row_cap", 2048)
    mem = store.get(str(mid), touch=False) or {}
    if not mem:
        raise KeyError("没有这条记忆：%s" % mid)
    content = mem.get("content") or ""
    offset = max(0, int(offset))
    body = content.encode("utf-8")[offset:]
    chunk = body[:cap]
    while chunk:
        try:
            text = chunk.decode("utf-8")
            break
        except UnicodeDecodeError:
            chunk = chunk[:-1]
    else:
        text = ""
    total = _b(content)
    nxt = offset + len(chunk)
    return {
        "id": str(mid),
        "title": mem.get("title") or "",
        "kind": mem.get("kind", ""),
        "state": mem.get("state", ""),
        "text": text,
        "bytes": len(chunk),
        "total_bytes": total,
        "offset": offset,
        "next_offset": nxt if nxt < total else None,
        "cap": cap,
    }


def _ver() -> str:
    try:
        from .version import VERSION
        return VERSION
    except Exception:
        return "?"


def cache_info() -> dict[str, Any]:
    """给自检/测试看：现在缓存了几块、最老一块多久了。"""
    with _cache_lock:
        return {"blocks": len(_cache), "ids": list(_cache.keys())[-5:]}


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()


def dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False)
