"""二元组倒排索引（W3 2026-12-05）

为什么要它
----------
``recall`` 里的「模糊通道」是全表 ``content_norm LIKE '%词%'``，实测单次 122~305ms，
在 NAS（常态 load 5~7）上是整条检索最慢的一环。中文查询切出来的词 **85% 是 2 个字**，
而 SQLite 的 trigram 分词器最少 3 个字才走索引，天然覆盖不到主场景（已否决）。

做法
----
「相邻两字」倒排：把每条 active 记忆的 ``content_norm`` 切成二元组集合，
建 ``bg2(bg, ids BLOB, n)``。查询时对每个词取「词内最稀有的那个二元组」的倒排当候选，
再用原表做一次带 ``rowid IN (候选)`` 的 SQL —— **SQL 一个字都不改，只是扫描范围从
13661 行缩到几百行**，所以命中集合、命中词数、排序、并列顺序全部与改造前一致。

实测（80 条真实查询）：命中集合 + 命中词数 80/80 完全一致，7.3ms vs 652ms。
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from typing import Iterable, Sequence

log = logging.getLogger("mnemo.bgindex")

SCHEMA = """
CREATE TABLE IF NOT EXISTS bg2 (bg TEXT PRIMARY KEY, ids BLOB, n INTEGER) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS bg2_meta (k TEXT PRIMARY KEY, v TEXT);
"""


def _pack(ids: Sequence[int]) -> bytes:
    out = bytearray()
    prev = 0
    for i in ids:
        d = i - prev
        prev = i
        while True:
            b = d & 0x7F
            d >>= 7
            if d:
                out.append(b | 0x80)
            else:
                out.append(b)
                break
    return bytes(out)


def _unpack(buf) -> list[int]:
    out: list[int] = []
    prev = 0
    cur = 0
    shift = 0
    for b in buf:
        cur |= (b & 0x7F) << shift
        if b & 0x80:
            shift += 7
        else:
            prev += cur
            out.append(prev)
            cur = 0
            shift = 0
    return out


def _meta(con, k: str, default=None):
    try:
        row = con.execute("SELECT v FROM bg2_meta WHERE k=?", (k,)).fetchone()
    except Exception:
        return default
    if not row:
        return default
    try:
        return json.loads(row[0])
    except Exception:
        return row[0]


def _set_meta(con, k: str, v) -> None:
    con.execute("INSERT INTO bg2_meta(k, v) VALUES(?, ?) "
                "ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, json.dumps(v)))


def build(con, batch: int = 20000) -> dict:
    """全量重建：先写 bg2_new，成功后原子换表。失败不影响在用的旧索引。"""
    t0 = time.time()
    con.executescript(SCHEMA)
    con.execute("DROP TABLE IF EXISTS bg2_new")
    con.execute("CREATE TABLE bg2_new (bg TEXT PRIMARY KEY, ids BLOB, n INTEGER) WITHOUT ROWID")

    rows = con.execute(
        "SELECT rowid, content_norm FROM memory WHERE state='active'"
    ).fetchall()
    post: dict[str, list[int]] = {}
    for rid, txt in rows:
        if not txt:
            continue
        seen = set()
        for i in range(len(txt) - 1):
            seen.add(txt[i:i + 2])
        for bg in seen:
            lst = post.get(bg)
            if lst is None:
                post[bg] = [rid]
            else:
                lst.append(rid)

    items = ((bg, _pack(sorted(v)), len(v)) for bg, v in post.items())
    buf = []
    for it in items:
        buf.append(it)
        if len(buf) >= batch:
            con.executemany("INSERT INTO bg2_new(bg, ids, n) VALUES (?,?,?)", buf)
            buf.clear()
    if buf:
        con.executemany("INSERT INTO bg2_new(bg, ids, n) VALUES (?,?,?)", buf)

    con.execute("DROP TABLE IF EXISTS bg2")
    con.execute("ALTER TABLE bg2_new RENAME TO bg2")
    watermark = con.execute(
        "SELECT count(*), coalesce(max(rowid),0), coalesce(max(updated_at),'') "
        "FROM memory WHERE state='active'").fetchone()
    _set_meta(con, "built_at", int(time.time()))
    _set_meta(con, "watermark", list(watermark))
    _set_meta(con, "n_grams", len(post))
    con.commit()
    return {
        "rows": len(rows),
        "grams": len(post),
        "seconds": round(time.time() - t0, 1),
        "bytes": con.execute("SELECT sum(length(ids)) FROM bg2").fetchone()[0],
        "watermark": list(watermark),
    }


def current_watermark(con) -> list:
    row = con.execute(
        "SELECT count(*), coalesce(max(rowid),0), coalesce(max(updated_at),'') "
        "FROM memory WHERE state='active'").fetchone()
    return list(row)


def is_fresh(con, max_age_s: int = 900) -> bool:
    """索引存在、未过期、且与 active 行水印一致。任一条不满足就当不可用。"""
    if _meta(con, "built_at") is None:
        return False
    if time.time() - int(_meta(con, "built_at")) > max_age_s:
        return False
    return _meta(con, "watermark") == current_watermark(con)


def is_usable(con, max_age_s: int = 900) -> tuple[bool, int]:
    """宽松可用判定：索引没过期，且老行一条都没被改过。

    为什么不直接用 is_fresh：水印里带了 count 和 max(rowid)，写入新记忆后必然
    不相等，于是整题退回全表 LIKE（慢一倍多）。但绝大多数情况只是尾巴上多了
    几行，老行没动过 —— 这时旧索引仍然完备，把新行并进候选即可。

    返回 (可用, 旧水印里的 max_rowid)，调用方拿它去补 new_rows()。
    判"老行没被改过"用 rowid <= old_max 这部分 active 行的 max(updated_at)：
    老行改内容 / 归档 / 复活都会让这个值变，保守回退，不赌。
    """
    built = _meta(con, "built_at")
    if built is None:
        return False, 0
    built = int(built)
    age = time.time() - built
    if age > max_age_s or age < 2:
        # 建完 2 秒内不信任：updated_at 只到秒，同一秒里的改动看不出来
        return False, 0
    wm = _meta(con, "watermark")
    if not wm:
        return False, 0
    try:
        old_max = int(wm[1])
        old_upd = wm[2] or ""
    except Exception:
        return False, 0
    cur_upd = con.execute(
        "SELECT coalesce(max(updated_at),'') FROM memory "
        "WHERE state='active' AND rowid <= ?", (old_max,)).fetchone()[0] or ""
    if cur_upd != old_upd:
        return False, 0
    return True, old_max


def is_usable_churn(con, max_age_s: int = 604800, churn_cap: int = 300
                    ) -> tuple[bool, int, str, list[int]]:
    """W3-2026-12-05（B-208）：保守判定的真实代价是"改一行、整题退回全表"。

    is_usable 要求老行的 max(updated_at) 与建索引时完全相等。实测 00:25 只有
    **1 条**老记忆被 touch 过（max(updated_at) 从 22:58:35 变成 00:25:13），
    从那以后所有 like 查询整题退回全表 LIKE —— 日志里 `fallback` 从 4 涨到 106。
    这等于把"一条改动"放大成"索引作废"。

    这里改成按条数判：老行里 updated_at 变过的条数 <= churn_cap 仍算可用，
    把这些行连同新尾巴一起并进候选。候选只是超集，SQL 会重新验词并排序，
    命中集合与结果顺序不变（多扫几百行，远比全表 LIKE 便宜）。
    超过 cap 才判不可用，交给后台重建。

    返回 (可用, 旧 max_rowid, 旧 updated_at, 变更行 rowid 列表)。
    """
    built = _meta(con, "built_at")
    if built is None:
        return False, 0, "", []
    built = int(built)
    age = time.time() - built
    if age > max_age_s or age < 2:
        return False, 0, "", []
    wm = _meta(con, "watermark")
    if not wm:
        return False, 0, "", []
    try:
        old_max = int(wm[1])
        old_upd = wm[2] or ""
    except Exception:
        return False, 0, "", []
    try:
        ch = [r[0] for r in con.execute(
            "SELECT rowid FROM memory WHERE state='active' AND rowid <= ? "
            "AND updated_at > ? LIMIT ?", (old_max, old_upd, int(churn_cap) + 1))]
    except Exception:
        return False, 0, "", []
    if len(ch) > churn_cap:
        return False, 0, "", []
    return True, old_max, old_upd, ch


def new_rows(con, old_max_rowid: int, cap: int = 2000) -> list[int]:
    """索引建好之后新增的 active 行。rowid 单调递增，只看 > 旧 max_rowid。"""
    return [r[0] for r in con.execute(
        "SELECT rowid FROM memory WHERE state='active' AND rowid > ? LIMIT ?",
        (int(old_max_rowid), cap + 1))]


def refresh_decision(con, tail_max: int = 2000, churn_max: int = 300,
                     hard_age: int = 604800) -> tuple[bool, str, int, int]:
    """要不要整表重建？返回 (need, 原因, tail, churn)。

    W3-2026-12-05（B-175b）：不能看水印相等与否来决定重建。
    水印里带了 max(updated_at)，任何一行被 touch（访问计数、重要度衰减、
    归档复活）都会让它不等，于是「有人动了一下」就烧一次 13~24 秒全量重建。
    实测 06:39 / 06:45 / 07:00 三次，每次都是几千行没变、只有零星几行动过。

    判定顺序：
      1) 索引不存在 / 超过 hard_age → 建；
      2) 老行一条没改（is_usable），只在尾巴上多了新行 → 尾巴没超 cap 就不建；
      3) 老行有改动 → 数一下自建索引以来被动过的 active 行，攒够 churn_max 才建。
    代价是「改过内容的老行，其新词暂时搜不到」，上限就是 churn_max 行。
    """
    if _meta(con, "built_at") is None:
        return True, "no index", 0, 0
    built = int(_meta(con, "built_at"))
    ok, old_max = is_usable(con, hard_age)
    tail = 0
    try:
        tail = len(new_rows(con, old_max, tail_max)) if old_max else 0
    except Exception:
        tail = 0
    if ok:
        if tail <= tail_max:
            return False, "fresh tail=%d" % tail, tail, 0
        return True, "tail=%d>cap%d" % (tail, tail_max), tail, 0
    # 老行有改动时 is_usable 返回的 old_max 是 0，必须自己从水印里取，
    # 否则「改动 + 大量新增」同时发生时会漏看尾巴（实测 F 用例 tail 恒为 0）。
    try:
        _wm = _meta(con, "watermark") or [0, 0]
        tail = len(new_rows(con, int(_wm[1]), tail_max + 1))
    except Exception:
        pass
    iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(built))
    try:
        churn = con.execute(
            "SELECT count(*) FROM memory WHERE state='active' AND updated_at >= ?",
            (iso,)).fetchone()[0] or 0
    except Exception:
        return True, "probe failed", tail, 0
    if churn >= churn_max or tail > tail_max:
        return True, "churn=%d tail=%d" % (churn, tail), tail, churn
    return False, "churn=%d<=cap%d tail=%d" % (churn, churn_max, tail), tail, churn


def candidates(con, terms: Iterable[str], cap: int = 8000) -> list[int] | None:
    """每个词取词内最稀有的二元组，返回候选 rowid 并集。

    返回 None 表示「这次别用索引」（索引缺失、或候选太大失去意义），
    调用方应当回退到原来的全表 LIKE，行为完全不变。
    """
    seen: set[int] = set()
    terms = list(terms)
    # W3-2026-12-05：LIKE 里 % 和 _ 是通配符（"_t" 会匹配任意字符+t），
    # 倒排是字面二元组 —— 两者对含下划线/百分号的词集合不等。这类词直接
    # 放弃索引、回退全表 LIKE，保证结果与改造前逐条相同。
    for t in terms:
        if "%" in (t or "") or "_" in (t or ""):
            return None
    for t in terms:
        t = (t or "").strip()
        if len(t) < 2:
            return None
        grams = {t[i:i + 2] for i in range(len(t) - 1)}
        best = None
        miss = False
        for g in grams:
            row = con.execute("SELECT n, ids FROM bg2 WHERE bg=?", (g,)).fetchone()
            if row is None:
                # 词里有一个二元组全库都不存在 → 这个词自己不可能命中。
                # 注意是「这个词跳过」，不是「整题跳过」：like 通道是 OR 语义，
                # 别的词照样该命中（2026-12-05 修：早先 return [] 会把整题结果抹平，
                # 实测「档位分几层」就这么被清空的）。
                miss = True
                break
            if best is None or row[0] < best[0]:
                best = (row[0], row[1])
        if miss or best is None:
            continue
        seen.update(_unpack(best[1]))
        if len(seen) > cap:
            return None
    return sorted(seen)

_BUILD_LOCK = threading.Lock()


def start_refresher(store, interval: int = 300) -> "threading.Thread | None":
    """独立保鲜线程：每 5 分钟看一眼，水印变了就重建。

    为什么不挂在进程内调度器上：那个循环默认 30 分钟一轮（MNEMO_CHECK_MIN），
    写一次库就要等半小时才重建，等于索引大半时间不可用。这里单独一条线程，
    周期短、只做这一件事，失败不影响别的事。
    """
    def loop() -> None:
        time.sleep(20)
        while True:
            try:
                enabled = False
                try:
                    enabled = bool(store.db.policy().get("like.index.enabled", False))
                except Exception:
                    enabled = False
                if enabled:
                    # W3-2026-12-05（B-175b）：刷新线程以前只看「水印变没变」，
                    # 而水印带 max(updated_at)，任何一行被 touch 就不等 —— 5 分钟一轮
                    # 几乎每轮都重建一次 13~24 秒。改用与调度器同一套 refresh_decision。
                    try:
                        _pol = store.db.policy()
                    except Exception:
                        _pol = {}
                    def _polint(k, d):
                        try:
                            return int(float(_pol.get(k, d) or d))
                        except Exception:
                            return d
                    tail_max = _polint("like.index.tail_max", 2000)
                    churn_max = _polint("like.index.churn_max", 300)
                    hard_age = _polint("like.index.max_age_hard", 604800)
                    try:
                        rc = sqlite3.connect("file:%s?mode=ro" % store.db.path,
                                             uri=True, timeout=30.0)
                        try:
                            rc.row_factory = sqlite3.Row
                            need, why, _t, _c = refresh_decision(rc, tail_max, churn_max, hard_age)
                        finally:
                            rc.close()
                    except Exception:
                        need, why = True, "probe failed"
                    if not need:
                        log.info("bgindex refresh deferred: %s", why)
                    if need and _BUILD_LOCK.acquire(blocking=False):
                        try:
                            con = sqlite3.connect(str(store.db.path), timeout=60)
                            con.execute("PRAGMA busy_timeout=60000")
                            try:
                                r = build(con)
                                log.info("bgindex refreshed: rows=%s grams=%s %.1fs",
                                         r.get("rows"), r.get("grams"), r.get("seconds"))
                            finally:
                                con.close()
                        finally:
                            _BUILD_LOCK.release()
            except Exception as exc:
                log.warning("bgindex refresher: %s", exc)
            time.sleep(interval)

    t = threading.Thread(target=loop, name="bgindex-refresher", daemon=True)
    t.start()
    return t