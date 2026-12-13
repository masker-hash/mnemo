# -*- coding: utf-8 -*-
"""晋升（extract_candidate → memory）的回归测试：只挑该挑的、dry 不动库、幂等、晋升前去重。

背景（2026-12-12）：抽取侧一直缺"落库"这一步——ADD 堆在影子表里，代码里没有任何
promote，前面所有抽取永远到不了 memory。本测试盯六件事：
① 只处理 status=pending 且 action=ADD；② dry 不写库也不调 remember；
③ 写成功后 status/promoted_id 落地，重跑为 0（幂等）；④ 记忆侧合并（created=False）；
⑤ limit 生效；⑥ 本批语义重复标 dup_skipped 且不写。

跑法：python scripts/test_extract_promote.py
"""
import sys
import tempfile
import shutil
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mnemo import db as dbmod        # noqa: E402
from mnemo import extract_v2 as m    # noqa: E402


class StubStore:
    """只实现 promote_pending 用到的那点东西。s=None 时语义去重会失败→按不去重处理。"""

    s = None

    def __init__(self, db, created=True):
        self.db = db
        self.calls = []
        self._created = created
        self._n = 0

    def remember(self, content, **kw):
        self.calls.append({"content": content, **kw})
        self._n += 1
        return {"id": "mem_%d" % self._n, "created": self._created}


def seed(db, rows, tag=""):
    for i, (status, action, text) in enumerate(rows):
        db.execute(
            "INSERT INTO extract_candidate(id,session_id,scope,client,text,kind,confidence,"
            "source_ids,quote,status,action,gate_json,similar_ids,created_at,decided_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("ec%s%d" % (tag, i), "s1", "default", "", text, "fact", 0.8, "[]", "quote-%d" % i,
             status, action, "{}", "[]", "2026-12-12T00:00:%02dZ" % i, None))
    db.commit()


def main() -> int:
    res = []
    td = tempfile.mkdtemp()
    d = dbmod.Database(Path(td) / "p.db")
    try:
        seed(d, [("pending", "ADD", "直查条一旦命中就必占第 1 名，这是 score 恒为 1.0 的设计造成的。"),
                 ("pending", "ADD", "短"),
                 ("pending", "NOOP", "这条不该被选中，因为动作不是 ADD。"),
                 ("promoted", "ADD", "这条已经晋升过，不该再来一遍。"),
                 ("pending", "UPDATE", "UPDATE 要改已有条目，需要目标 id，留人工。")], tag="a")
        st = StubStore(d)

        # ① dry：只列出 1 条可晋升，正文太短的跳过；不调 remember、不改状态
        got = m.promote_pending(st, dry=True, limit=10, batch_dedupe=False)
        ok1 = (got["promoted"] == 0 and got["skipped"] == 1 and len(st.calls) == 0
               and len([x for x in got["items"] if x["ok"]]) == 1
               and d.q("SELECT COUNT(*) c FROM extract_candidate WHERE status='pending'")[0]["c"] == 4)
        print(f"{'PASS' if ok1 else 'FAIL'} dry 只列清单：可晋升 {len([x for x in got['items'] if x['ok']])} 条、"
              f"太短 {got['skipped']} 条、remember 调用 {len(st.calls)} 次")
        res.append(ok1)

        # ② 真写：1 条成功；remember 传 force=True 且带 promoted_from；状态落地
        got = m.promote_pending(st, dry=False, limit=10, batch_dedupe=False)
        row = d.q("SELECT status,promoted_id FROM extract_candidate WHERE id='eca0'")[0]
        ok2 = (got["promoted"] == 1 and len(st.calls) == 1
               and st.calls[0].get("force") is True
               and st.calls[0].get("meta", {}).get("promoted_from") == "eca0"
               and row["status"] == "promoted" and row["promoted_id"] == "mem_1")
        print(f"{'PASS' if ok2 else 'FAIL'} 真写：status={row['status']}、"
              f"promoted_id={row['promoted_id']}、force={st.calls[0].get('force') if st.calls else None}")
        res.append(ok2)

        # ③ 幂等：再跑一次，没有新的可晋升（NOOP/UPDATE/promoted 都不选）
        got = m.promote_pending(st, dry=False, limit=10, batch_dedupe=False)
        ok3 = got["promoted"] == 0 and len(st.calls) == 1
        print(f"{'PASS' if ok3 else 'FAIL'} 幂等：第二次写入 {got['promoted']} 条、remember 累计 {len(st.calls)} 次")
        res.append(ok3)

        # ④ 并入已有（remember 返回 created=False）→ status=merged，不重复建
        d.execute("UPDATE extract_candidate SET status='noop' WHERE status='pending'")
        d.commit()
        seed(d, [("pending", "ADD", "服务器 URL 不能只填 http://192.0.2.10:7788，必须加 /mcp。")], tag="b")
        st2 = StubStore(d, created=False)
        got = m.promote_pending(st2, dry=False, limit=5, batch_dedupe=False)
        ok4 = (got["merged"] == 1 and got["promoted"] == 0
               and d.q("SELECT status FROM extract_candidate WHERE id='ecb0'")[0]["status"] == "merged")
        print(f"{'PASS' if ok4 else 'FAIL'} 并入已有：merged={got['merged']}")
        res.append(ok4)

        # ⑤ limit 生效
        d.execute("UPDATE extract_candidate SET status='noop' WHERE status='pending'")
        d.commit()
        seed(d, [("pending", "ADD", "第 %d 条待晋升的架构规则事实，正文足够长。" % i) for i in range(5)], tag="c")
        got = m.promote_pending(StubStore(d), dry=True, limit=2, batch_dedupe=False)
        ok5 = len([x for x in got["items"] if x["ok"]]) == 2
        print(f"{'PASS' if ok5 else 'FAIL'} limit=2 只列 2 条")
        res.append(ok5)

        # ⑥ 晋升前语义去重：重复的标 dup_skipped、不写；保留那条照写
        d.execute("UPDATE extract_candidate SET status='noop' WHERE status='pending'")
        d.commit()
        seed(d, [("pending", "ADD", "授权允许的是“能扫描”，并不等于可以随便查看或转用邮箱内容。"),
                 ("pending", "ADD", "该授权允许的是“能扫描”，并不等于可以随便查看或转发。")], tag="d")
        st4 = StubStore(d)

        def fake_dedupe(_store, texts):
            return {1: 0}          # 第 2 条并入第 1 条

        got = m.promote_pending(st4, dry=False, limit=5, dedupe_fn=fake_dedupe)
        rows = {r["id"]: r["status"] for r in
                d.q("SELECT id,status FROM extract_candidate WHERE id IN ('ecd0','ecd1')")}
        ok6 = (got["promoted"] == 1 and got["dup_skipped"] == 1 and len(st4.calls) == 1
               and rows.get("ecd1") == "dup_skipped" and rows.get("ecd0") == "promoted")
        print(f"{'PASS' if ok6 else 'FAIL'} 晋升前去重：写 {got['promoted']} 条、跳过重复 {got['dup_skipped']} 条，状态 {rows}")
        res.append(ok6)

        # ⑦ 日配额夹紧（纯函数）：0=不限、还剩几条就放几条、用完就是 0
        ok7 = (m._clamp_by_daily_cap(20, 0, 5) == 20
               and m._clamp_by_daily_cap(20, 30, 5) == 20
               and m._clamp_by_daily_cap(20, 30, 25) == 5
               and m._clamp_by_daily_cap(20, 30, 30) == 0
               and m._clamp_by_daily_cap(20, 30, 40) == 0)
        print(f"{'PASS' if ok7 else 'FAIL'} 日配额夹紧："
              f"不限→{m._clamp_by_daily_cap(20, 0, 5)}、余5→{m._clamp_by_daily_cap(20, 30, 25)}、"
              f"用完→{m._clamp_by_daily_cap(20, 30, 30)}")
        res.append(ok7)

        # ⑧ 日配额落到 promote_pending：今天已晋升 2 条且 cap=2 → 一条都不许写；
        #    把 cap 抬到 3 → 只放 1 条。配额按 decided_at 当天计数，重启不丢。
        d.execute("UPDATE extract_candidate SET status='noop' WHERE status='pending'")
        d.commit()
        seed(d, [("pending", "ADD", "第 %d 条日配额测试用的架构事实，正文足够长。" % i)
                 for i in range(4)], tag="e")
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        # 前面几步写进去的 promoted/merged 都算"今天"，先挪到很久以前，好让"今天"从 0 起算
        d.execute("UPDATE extract_candidate SET decided_at='2026-01-01T00:00:00Z' "
                  "WHERE status IN ('promoted','merged')")
        seed(d, [("promoted", "ADD", "今天已经写进库的第 %d 条。" % i) for i in range(2)], tag="f")
        d.execute("UPDATE extract_candidate SET decided_at=? WHERE id LIKE 'ecf%'", (now,))
        d.execute("INSERT OR REPLACE INTO policy(key,value,updated_at) "
                  "VALUES('extract.promote_daily_cap','2',?)", (now,))
        d.commit()
        # policy() 自 2026-12-14 起有 3 秒内存缓存，只有 set_policy() 会主动作废。
        # 这里为了精确控制 updated_at 走的是裸 SQL，不手动清就会读到旧值，
        # ⑧⑨ 两条断言会假挂（实测就是这么挂的）。
        d._policy_cache = None
        st5 = StubStore(d)
        used = m.promote_used_today(st5)
        got = m.promote_pending(st5, dry=True, limit=10, batch_dedupe=False)
        got2 = m.promote_pending(st5, dry=True, limit=10, batch_dedupe=False, daily_cap=3)
        ok8 = (used == 2 and got.get("note", "").startswith("daily-cap")
               and len(st5.calls) == 0
               and len([x for x in got2["items"] if x["ok"]]) == 1)
        print(f"{'PASS' if ok8 else 'FAIL'} 日配额生效：今天已写 {used} 条、cap=2 → "
              f"{got.get('note') or '未拦住'}；cap=3 → 放 {len([x for x in got2['items'] if x['ok']])} 条")
        res.append(ok8)

        # ⑨ 新优先（fresh-share）：积压多时别让老 pending 把新条目压几天。
        #    实测背景：40 条配额里 19 条是历史积压，三场新抽的 75 条 ADD 只落进 21 条。
        #    share=0.5、limit=4 → 2 条取最近的、2 条按 FIFO 补；share=0 时一位不改。
        d.execute("UPDATE extract_candidate SET status='noop' WHERE status='pending'")
        d.commit()
        d.execute("INSERT OR REPLACE INTO policy(key,value,updated_at) "
                  "VALUES('extract.promote_fresh_share','0.5',?)", (now,))
        d.commit()
        d._policy_cache = None      # 同上：裸 SQL 改配置，必须手动作废缓存
        seed(d, [("pending", "ADD", "很久以前积压的第 %d 条候选事实，正文足够长。" % i) for i in range(3)], tag="g")
        d.execute("UPDATE extract_candidate SET created_at='2026-06-01T00:00:01Z' WHERE id LIKE 'ecg%'")
        seed(d, [("pending", "ADD", "刚刚抽出来的第 %d 条候选事实，正文足够长。" % i) for i in range(3)], tag="h")
        d.execute("UPDATE extract_candidate SET created_at=? WHERE id LIKE 'ech%'", (now,))
        d.commit()
        st6 = StubStore(d)
        got = m.promote_pending(st6, dry=True, limit=4, batch_dedupe=False, daily_cap=0)
        picked = [x["id"] for x in got["items"] if x["ok"]]
        n_fresh = len([p for p in picked if p.startswith("ech")])
        ok9 = (len(picked) == 4 and n_fresh == 2)
        print(f"{'PASS' if ok9 else 'FAIL'} 新优先：limit=4 里 {n_fresh} 条来自最近 3 天（{picked}）")
        res.append(ok9)

        # ⑩ share 缺省为 0 → 仍然纯 FIFO，老的三条先选
        d.execute("DELETE FROM policy WHERE key='extract.promote_fresh_share'")
        d.commit()
        d._policy_cache = None      # 删键同样要让缓存失效，否则⑩还会读到 0.5
        st7 = StubStore(d)
        got = m.promote_pending(st7, dry=True, limit=2, batch_dedupe=False, daily_cap=0)
        picked = [x["id"] for x in got["items"] if x["ok"]]
        ok10 = len([p for p in picked if p.startswith("ecg")]) == 2
        print(f"{'PASS' if ok10 else 'FAIL'} 默认仍 FIFO：{picked}")
        res.append(ok10)

        print(f"\n{sum(res)}/{len(res)} 通过")
        return 0 if all(res) else 1
    finally:
        try:
            d.conn.close()
        except Exception:
            pass
        shutil.rmtree(td, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
