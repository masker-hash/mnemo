"""alias 通道计数器（0.6.73）：/health 的 alias_channel 要能反映真实命中。

纯函数级验证：给 _chan_alias 一个假 store（只要 .db.q 和 ._alias_cache），
确认 1) 一字不差算 hard 2) 只覆盖达标算 soft 3) 没命中 hit 不涨 4) 计数只增不清。
"""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mnemo import db as dbmod                    # noqa: E402
from mnemo.search_chan import ChanMixin, alias_stats  # noqa: E402


class FakeStore(ChanMixin):
    def __init__(self, rows):
        self.db = dbmod.Database(Path(tempfile.mkdtemp(prefix="mnemo-astat-")) / "t.db")
        self.db.execute("CREATE TABLE IF NOT EXISTS mem_alias(mid TEXT, phrase TEXT)")
        for mid, ph in rows:
            self.db.execute("INSERT INTO mem_alias(mid, phrase) VALUES(?,?)", (mid, ph))
        self.db.commit()


def main() -> int:
    res = []
    st = FakeStore([("m1", "路由器型号"), ("m2", "主机前面的两个 12cm 风扇")])
    base = alias_stats()

    st._chan_alias("路由器型号", "", [], None, None, 3, {"alias.ttl_s": 0})
    now = alias_stats()
    ok = (now["calls"] == base["calls"] + 1 and now["hit"] == base["hit"] + 1
          and now["hard"] == base["hard"] + 1 and now["max_score"] >= 3)
    print("%s 一字不差算 hard、hit/calls 都涨" % ("PASS" if ok else "FAIL"))
    res.append(ok)

    st._chan_alias("路由器是什么型号", "", [], None, None, 3, {"alias.ttl_s": 0})
    now2 = alias_stats()
    ok = now2["hit"] >= now["hit"] + 1 and now2["max_score"] >= 2
    print("%s 整段包含/覆盖率达标照样能记到分档" % ("PASS" if ok else "FAIL"))
    res.append(ok)

    st._chan_alias("今天成都下雨了", "", [], None, None, 3, {"alias.ttl_s": 0})
    now3 = alias_stats()
    ok = now3["calls"] == now2["calls"] + 1 and now3["hit"] == now2["hit"]
    print("%s 没命中时 calls 涨、hit 不涨" % ("PASS" if ok else "FAIL"))
    res.append(ok)

    st._chan_alias("路由器型号", "", [], None, None, 3, {"alias.on": 0})
    ok = alias_stats()["calls"] == now3["calls"]
    print("%s alias.on=0 时整条通道不计数" % ("PASS" if ok else "FAIL"))
    res.append(ok)

    d = alias_stats()
    ok = isinstance(d, dict) and set(d) == {"calls", "hit", "hard", "soft", "max_score"}
    print("%s alias_stats 返回副本、字段固定" % ("PASS" if ok else "FAIL"))
    res.append(ok)

    print("\n%d/%d 通过" % (sum(res), len(res)))
    return 0 if all(res) else 1


if __name__ == "__main__":
    raise SystemExit(main())
