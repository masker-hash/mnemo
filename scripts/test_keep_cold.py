# -*- coding: utf-8 -*-
"""人工冷层标记（meta.keep_cold）的回归测试。

背景（2026-12-13）：`scripts/ops/freeze_cold.py` 把 1,109 条转成 cold 之后，
forgetting 每 30 分钟跑一轮，imp_cap 分支里写死了"cold/archived 存量一律回 active"，
于是 3 分钟后这批条被原样写回（active 3,249 → 2,140 → 3,250）。人工冷层等于无效。

现在：认 meta.keep_cold 标记，gc 不得把它捞回。这里守住三件事——
1. 打了标记的 cold 跑完 gc 仍是 cold；
2. 没打标记的 cold 照旧回 active（不破坏原机制）；
3. meta 是坏 JSON 时按"没标记"处理，不许把条目卡死在 cold。

跑法：python scripts/test_keep_cold.py
"""
import json
import shutil
import sys
import tempfile
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mnemo import db as dbmod          # noqa: E402
from mnemo import forgetting as fg     # noqa: E402


def seed(db, mid, state, meta):
    """按 memory 表的全部 NOT NULL 列写一条最小合法的条。"""
    _c = "测试内容 %s" % mid
    _t = "2026-01-01T00:00:00Z"
    db.execute(
        "INSERT INTO memory(id, kind, scope, title, content, content_norm, content_hash, tags, entities, "
        "source, actor, importance, confidence, pinned, access_count, useful_count, useless_count, "
        "revision, state, retention, created_at, updated_at, stored_at, meta, source_ids, quote, ctx_prefix) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (mid, "doc", "ext:test", "", _c, _c, _c, "", "", "test", "",
         0.3, 0.5, 0, 0, 0, 0, 1, state, 0.5, _t, _t, _t, meta, "", "", ""),
    )


def main() -> int:
    res = []
    tmp = tempfile.mkdtemp(prefix="mnemo_keepcold_")
    # gc 在判定与写库阶段要用到的 s 字段，全部给上（后面盘点步骤缺字段会抛，不影响已落的 state）
    s = types.SimpleNamespace(
        data_dir=tmp, half_life_days=30, cold_threshold=0.6, archive_threshold=0.35,
        purge_threshold=0.2, retention_days=90, retention_purge=False, tombstone_days=30,
        max_active=20000, immunity_importance=0.85, immunity_access=8,
    )
    d = dbmod.Database(Path(tmp) / "t.db")
    st = types.SimpleNamespace(db=d, s=s)
    try:
        seed(d, "mem_keep", "cold", json.dumps({"keep_cold": True}))
        seed(d, "mem_plain", "cold", "{}")
        seed(d, "mem_broken", "cold", "{not json")
        # 线上是 imp_cap 模式（就是这一支写死"cold 一律回 active"，本案的发源地）
        d.execute("INSERT OR REPLACE INTO policy(key, value, updated_at, note) "
                  "VALUES('forget.mode', '\"imp_cap\"', '2026-01-01T00:00:00Z', 'test')")
        d.commit()

        eng = fg.ForgettingEngine(st)
        crash = ""
        try:
            eng.run(apply=True)
        except Exception as exc:            # 这里必须不抛：gc 是定时任务，抛一次就等于整轮白跑
            crash = "%s: %s" % (type(exc).__name__, exc)
            print("（gc 抛错：%s）" % crash)

        rows = {r["id"]: r["state"] for r in d.q("SELECT id, state FROM memory")}

        ok0 = not crash
        print("%s gc 全程跑完不抛错（%s）" % ("PASS" if ok0 else "FAIL", crash or "无异常"))
        res.append(ok0)

        ok1 = rows.get("mem_keep") == "cold"
        print("%s 打了 keep_cold 的仍是 cold（实际 %s）" % ("PASS" if ok1 else "FAIL", rows.get("mem_keep")))
        res.append(ok1)

        ok2 = rows.get("mem_plain") == "active"
        print("%s 没打标记的照旧回 active（实际 %s）" % ("PASS" if ok2 else "FAIL", rows.get("mem_plain")))
        res.append(ok2)

        ok3 = rows.get("mem_broken") == "active"
        print("%s 坏 meta 按没标记处理（实际 %s）" % ("PASS" if ok3 else "FAIL", rows.get("mem_broken")))
        res.append(ok3)

        # 纯函数口径
        ok4 = (fg.is_keep_cold({"meta": '{"keep_cold": true}'}) is True
               and fg.is_keep_cold({"meta": "{}"}) is False
               and fg.is_keep_cold({"meta": "{"}) is False
               and fg.is_keep_cold({}) is False
               and fg.is_keep_cold({"meta": '{"keep_cold": "yes"}'}) is False)
        print("%s is_keep_cold 只认布尔 true" % ("PASS" if ok4 else "FAIL"))
        res.append(ok4)
    finally:
        try:
            d.close()
        except Exception:
            pass
        shutil.rmtree(tmp, ignore_errors=True)

    print("\n合计 %d/%d 通过" % (sum(res), len(res)))
    return 0 if all(res) else 1


if __name__ == "__main__":
    raise SystemExit(main())
