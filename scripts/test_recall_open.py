# -*- coding: utf-8 -*-
"""开场包（recall mode=open）的三条规矩回归测试。

背景（2026-12-13，0.6.47）：加了对拍工具 `_pclab/tools/open_snapshot.py`，
第一次把线上库副本的开场包原样打出来，6 条「最近写入」里 5 条是
test:audit 的「audit-probe 写入吞吐测试第 19 条」；改掉脚手架后又有 3 条
doc_chunk 的表格行（"| 模型 | 次数 | token |"）。开场包是新会话第一屏，
这些不是主人的世界状态。

这里守住三件事：
1. 脚手架域（test/bench/replay/eval/probe/s20）不许进开场包；
2. 「最近事」段只收 fact/diary/decision/event/note/rule/procedure/identity/preference，
   doc_chunk 这种文档块不进；
3. title 以「进度·」开头的最新一条要进，且带 progress 标记。

跑法：python scripts/test_recall_open.py
"""
import os
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def seed(db, mid, kind, scope, title, content, created_at, importance=0.3, pinned=0):
    """按 memory 表的全部 NOT NULL 列写一条最小合法的条。"""
    _t = created_at
    db.execute(
        "INSERT INTO memory(id, kind, scope, title, content, content_norm, content_hash, tags, entities, "
        "source, actor, importance, confidence, pinned, access_count, useful_count, useless_count, "
        "revision, state, retention, created_at, updated_at, stored_at, meta, source_ids, quote, ctx_prefix) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (mid, kind, scope, title, content, content.lower(), content.lower(), "", "", "test", "",
         importance, 0.5, pinned, 0, 0, 0, 1, "active", 0.5, _t, _t, _t, "{}", "", "", ""),
    )


def main() -> int:
    res = []
    tmp = tempfile.mkdtemp(prefix="mnemo_open_")
    os.environ["MNEMO_DATA_DIR"] = tmp
    os.environ.pop("MNEMO_DB", None)
    try:
        from mnemo.config import Settings
        from mnemo.store import MemoryStore

        stt = Settings.from_env()
        st = MemoryStore(stt)
        d = st.db
        # 最新一条是脚手架，次新是文档块，第三新是正常事实 —— 顺序就是线上踩到的顺序
        seed(d, "mem_audit", "note", "test:audit", "", "audit-probe 写入吞吐测试第 19 条",
             "2026-12-13T12:00:00Z")
        seed(d, "mem_docchunk", "doc_chunk", "ext:edgeever", "", "| 模型 | 次数 | token |",
             "2026-12-13T11:59:00Z")
        seed(d, "mem_fact", "fact", "owner", "", "主人养了一只猫叫团子",
             "2026-12-13T11:58:00Z")
        seed(d, "mem_old_prog", "insight", "mnemo", "进度·0.6.46 上线（aaa)",
             "旧进度", "2026-12-13T11:00:00Z", importance=0.7)
        seed(d, "mem_new_prog", "insight", "mnemo", "进度·0.6.47 上线（bbb）",
             "新进度：开场包踢掉脚手架", "2026-12-13T11:30:00Z", importance=0.7)
        seed(d, "mem_pin", "rule", "owner", "", "铁律：先看再改", "2026-12-01T00:00:00Z",
             importance=1.0, pinned=1)
        d.commit()

        r = st.recall("", mode="open", client="test-open", limit=2)
        items = r["items"]
        scopes = [x["scope"] for x in items]
        kinds = [x["kind"] for x in items]
        ids = [x["id"] for x in items]

        ok1 = not any(s.startswith(("test", "bench", "replay", "eval", "probe", "s20")) for s in scopes)
        print("%s 脚手架域不进开场包（scopes=%s）" % ("PASS" if ok1 else "FAIL", scopes))
        res.append(ok1)

        ok2 = "doc_chunk" not in kinds
        print("%s 文档块不当「最近事」（kinds=%s）" % ("PASS" if ok2 else "FAIL", kinds))
        res.append(ok2)

        ok3 = "mem_new_prog" in ids and "mem_old_prog" not in ids
        print("%s 只取最新一条「进度·」（ids=%s）" % ("PASS" if ok3 else "FAIL", ids))
        res.append(ok3)

        ok4 = bool(items) and items[-1].get("progress") is True and items[-1]["id"] == "mem_new_prog"
        print("%s 进度条带 progress 标记且在末尾（last=%s）"
              % ("PASS" if ok4 else "FAIL", items[-1].get("progress") if items else None))
        res.append(ok4)

        ok5 = "mem_fact" in ids
        print("%s 正常事实照常进（ids=%s）" % ("PASS" if ok5 else "FAIL", ids))
        res.append(ok5)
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
