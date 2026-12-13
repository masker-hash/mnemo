"""事实抽取的补抽待办：限流/失败时不再"这段记忆就永远没事实"。

起因（2026-12-14 线上）：写记忆时顺带抽事实（`profile.extract=on`），画像抽取挂在写路径上。
模型端 429 打不通的时候，`extract_facts` 直接放弃，`store._bg_extract_profile` 只留一行
`profile extract skipped`，**这段记忆就再也没有事实了**——队列那边有行可捡回，这里没有。

所以加一张极小的待办表：抽失败（含限流）就把 memory id 记下来，后台线程等冷却过了再抽。
- 只存 id：正文还在 `memory.content`，重抽时再取，避免存两份内容。
- `tries` 每失败一次 +1，到 3 次就落定删除并记 oplog，避免一条永远抽不出来的记忆无限重试。
- 限流通用规则：冷却期内整轮直接返回（不打网络、不查表）。
"""
from __future__ import annotations

import logging
import time

from . import profile as mprofile
from .ratelimit import RateLimited, remaining as rl_remaining

log = logging.getLogger("mnemo.profile_backlog")

MAX_TRIES = 3
_TABLE = "profile_backlog"


def _ensure(db) -> None:
    db.execute(
        "CREATE TABLE IF NOT EXISTS profile_backlog("
        " mid TEXT PRIMARY KEY, added_at TEXT, tries INTEGER DEFAULT 0, note TEXT)")
    try:
        db.commit()
    except Exception:
        pass


def mark(db, mid: str, note: str = "") -> bool:
    """记下一条"事实没抽成"的记忆。已存在的只更新 note，不重置 tries。"""
    mid = str(mid or "").strip()
    if not mid:
        return False
    try:
        _ensure(db)
        db.execute(
            "INSERT INTO profile_backlog(mid, added_at, tries, note) VALUES(?,?,0,?) "
            "ON CONFLICT(mid) DO UPDATE SET note=excluded.note",
            (mid, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), str(note or "")[:160]),
        )
        db.commit()
        return True
    except Exception as exc:
        log.warning("backlog mark %s failed: %s", mid, exc)
        return False


def count(db) -> int:
    try:
        _ensure(db)
        return int(db.q1("SELECT count(*) AS n FROM profile_backlog")["n"] or 0)
    except Exception:
        return -1


def drain_once(store, limit: int = 2) -> dict:
    """抽几条待办。冷却期内整轮跳过；限流就本轮先停（tries 不动、行留着）。"""
    db = store.db
    res = {"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "done": 0, "failed": 0, "dropped": 0}
    left = rl_remaining()
    if left > 0:
        res["rate_limited"] = "cooldown %.0fs" % left
        return res
    try:
        _ensure(db)
        rows = db.q("SELECT mid, tries FROM profile_backlog ORDER BY added_at LIMIT ?",
                    (max(1, int(limit)),))
    except Exception as exc:
        res["error"] = str(exc)[:160]
        return res
    for r in rows:
        mid = str(r["mid"] or "")
        tries = int(r["tries"] or 0)
        if not mid:
            continue
        try:
            row = db.q1("SELECT content, state FROM memory WHERE id=?", (mid,))
            if not row or str(row["state"] or "") == "deleted":
                _drop(db, mid, "gone")
                res["dropped"] += 1
                continue
            facts = mprofile.extract_facts(store.s, str(row["content"] or ""))
            for f in facts:
                try:
                    mprofile.upsert(
                        db, f["s"], f["a"], f["v"],
                        unit=f.get("u", ""), source_id=mid, source_kind="extract", confidence=0.75,
                    )
                except Exception as exc:  # noqa: BLE001
                    log.info("backlog upsert failed: %s", exc)
            _drop(db, mid, "done")
            res["done"] += 1
            if facts:
                try:
                    db.oplog("profile_extract", mid, {"n": len(facts), "via": "backlog"},
                             actor="extract")
                except Exception:
                    pass
        except RateLimited as exc:
            res["rate_limited"] = str(exc)[:120]
            log.debug("backlog 冷却中，本轮先停（%s 原样留着）", mid)
            break
        except Exception as exc:  # noqa: BLE001
            tries += 1
            if tries >= MAX_TRIES:
                _drop(db, mid, "failed-%d:%s" % (tries, str(exc)[:60]))
                res["dropped"] += 1
                log.info("backlog 放弃 %s（%d 次）：%s", mid, tries, str(exc)[:100])
            else:
                try:
                    db.execute("UPDATE profile_backlog SET tries=?, note=? WHERE mid=?",
                               (tries, str(exc)[:160], mid))
                    db.commit()
                except Exception:
                    pass
                res["failed"] += 1
    if res["done"] or res["failed"] or res["dropped"]:
        dump = {k: v for k, v in res.items() if v}
        log.info("backlog: %s", dump)
        try:
            db.oplog("profile_backlog", "", res, actor="extract")
        except Exception:
            pass
    return res


def _drop(db, mid: str, note: str) -> None:
    try:
        db.execute("DELETE FROM profile_backlog WHERE mid=?", (mid,))
        db.commit()
        if note and note != "done":
            db.oplog("profile_backlog", mid, {"drop": note}, actor="extract")
    except Exception as exc:
        log.warning("backlog drop %s failed: %s", mid, exc)
