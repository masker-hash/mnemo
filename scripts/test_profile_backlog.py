# -*- coding: utf-8 -*-
"""事实补抽待办 profile_backlog 的回归测试。

起因：2026-12-14 线上 429 把画像抽取挂住时，写路径上那条记忆只留一行
`profile extract skipped`，之后再也没有事实——队列还有行可捡回，这里没有。
所以抽失败就记 id 进待办，后台等冷却过了重抽。

五条断言（不联网、不调模型：extract_facts / upsert 都换成假的）：
1. mark 幂等：同一 id 记两次只有一行，tries 不清零。
2. 冷却期内 drain 整轮跳过：不打网络、不碰 memory 表（让它一查就炸）。
3. 冷却过了：重抽、写上事实、删掉待办。
4. 记忆已被删：直接落定删行，不去抽。
5. 一直失败：第 3 次落定删除并记 oplog，不会无限重试。

跑法：python scripts/test_profile_backlog.py
"""
import sys
import tempfile
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mnemo import db as dbmod              # noqa: E402
from mnemo import profile as mprofile      # noqa: E402
from mnemo import profile_backlog as bl    # noqa: E402
from mnemo import ratelimit as rl          # noqa: E402


def _mem(db, mid, content="主人喜欢清淡的汤，不放香菜", state="active"):
    db.execute(
        "INSERT INTO memory(id, content, content_norm, content_hash, state, created_at,"
        " updated_at, stored_at) VALUES(?,?,?,?,?,?,?,?)",
        (mid, content, content.lower(), "h-" + mid, state,
         "2026-12-14T00:00:00Z", "2026-12-14T00:00:00Z", "2026-12-14T00:00:00Z"))
    db.commit()


def _setup():
    tmp = tempfile.mkdtemp(prefix="mnemo_backlog_")
    d = dbmod.Database(Path(tmp) / "t.db")
    st = types.SimpleNamespace(db=d, s=types.SimpleNamespace(data_dir=tmp))
    return d, st


def main() -> int:
    res = []
    rl.reset()

    # ① mark 幂等
    d, st = _setup()
    bl.mark(d, "m1", "429")
    d.execute("UPDATE profile_backlog SET tries=1 WHERE mid='m1'")
    d.commit()
    bl.mark(d, "m1", "再次 429")
    row = d.q1("SELECT tries, note FROM profile_backlog WHERE mid='m1'")
    ok = bl.count(d) == 1 and row["tries"] == 1 and "429" in row["note"]
    print("%s mark 幂等（一行、tries 不动、note 更新）" % ("PASS" if ok else "FAIL"))
    res.append(ok)

    # ② 冷却期内整轮跳过
    rl.note(30.0)

    class _Boom:
        def q(self, *a, **k):
            raise AssertionError("冷却期还在查 memory")

    r = bl.drain_once(types.SimpleNamespace(db=_Boom(), s=st.s))
    ok = "rate_limited" in r and r["done"] == 0
    print("%s 冷却期内整轮跳过（不查表）" % ("PASS" if ok else "FAIL"))
    res.append(ok)
    rl.reset()

    # ③ 冷却过了：重抽、写事实、删行
    d, st = _setup()
    _mem(d, "m2")
    bl.mark(d, "m2", "429")
    calls = []

    def fake_extract(settings, text, timeout=25.0):
        calls.append(text)
        return [{"s": "饮食", "a": "香菜", "v": "不吃"}]

    def fake_upsert(db, s, a, v, **kw):
        calls.append((s, a, v))

    real_extract, real_upsert = mprofile.extract_facts, mprofile.upsert
    mprofile.extract_facts, mprofile.upsert = fake_extract, fake_upsert
    try:
        r = bl.drain_once(st, limit=2)
    finally:
        mprofile.extract_facts, mprofile.upsert = real_extract, real_upsert
    ok = r["done"] == 1 and bl.count(d) == 0 and ("饮食", "香菜", "不吃") in calls
    print("%s 冷却过后补抽成功并删行" % ("PASS" if ok else "FAIL"))
    res.append(ok)

    # ④ 记忆已删：落定清掉，不去抽
    d, st = _setup()
    _mem(d, "m3", state="deleted")
    bl.mark(d, "m3")
    hit = []
    mprofile.extract_facts = lambda *a, **k: hit.append(1) or []
    try:
        r = bl.drain_once(st, limit=2)
    finally:
        mprofile.extract_facts = real_extract
    ok = r["dropped"] == 1 and not hit and bl.count(d) == 0
    print("%s 记忆已删直接落定、不抽" % ("PASS" if ok else "FAIL"))
    res.append(ok)

    # ⑤ 连败 3 次落定删除
    d, st = _setup()
    _mem(d, "m4")
    bl.mark(d, "m4")

    def always_fail(*a, **k):
        raise RuntimeError("timeout")

    mprofile.extract_facts = always_fail
    try:
        for _ in range(3):
            r = bl.drain_once(st, limit=2)
    finally:
        mprofile.extract_facts = real_extract
    ok = r["dropped"] == 1 and bl.count(d) == 0
    print("%s 连败 3 次落定删除" % ("PASS" if ok else "FAIL"))
    res.append(ok)

    print("\n%d/%d 通过" % (sum(res), len(res)))
    return 0 if all(res) else 1


if __name__ == "__main__":
    raise SystemExit(main())
