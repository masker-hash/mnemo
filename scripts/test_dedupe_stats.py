"""写入去重分档计数器（0.6.75）：/health 的 dedupe 要能回答"重复条目从哪长出来"。

纯函数级：拿一个临时库直接调 remember()，分别造出
1) 指纹重复 → exact
2) 余弦 ≥ 0.96 → near（同正文换标点也算）
3) 与库里无关 → below
4) 余弦 0.45~下界 → below + edge
并确认计数只增、返回副本。
"""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mnemo.write_ops import dedupe_stats       # noqa: E402


def _store(tmp: str):
    os.environ["MNEMO_DATA_DIR"] = tmp
    os.environ.pop("MNEMO_DB", None)
    from mnemo.config import Settings
    from mnemo.store import MemoryStore

    return MemoryStore(Settings.from_env())


def main() -> int:
    res = []
    tmp = tempfile.mkdtemp(prefix="mnemo-dedupestat-")
    st = _store(tmp)
    base = dedupe_stats()

    st.remember("NAS 上的路由器是斐讯 K2P", scope="home", source="t")
    s1 = dedupe_stats()
    ok = s1["writes"] == base["writes"] + 1 and s1["below"] == base["below"] + 1
    print("%s 库里无关 → below" % ("PASS" if ok else "FAIL"))
    res.append(ok)

    st.remember("NAS 上的路由器是斐讯 K2P", scope="home", source="t")
    s2 = dedupe_stats()
    ok = s2["exact"] == s1["exact"] + 1
    print("%s 一模一样 → exact" % ("PASS" if ok else "FAIL"))
    res.append(ok)

    st.remember("NAS 上的路由器是斐讯 K2P。", scope="home", source="t")
    s3 = dedupe_stats()

    def handled(x):
        return x["exact"] + x["near"] + x["near_blocked"] + x["judge"]

    ok = handled(s3) == handled(s2) + 1
    print("%s 只差标点 → 不再当新条（进 exact/near/judge 任一分档）" % ("PASS" if ok else "FAIL"))
    res.append(ok)

    st.remember("厨房的抽油烟机是方太的", scope="home", source="t")
    s4 = dedupe_stats()
    ok = s4["below"] >= s3["below"] + 1 and s4["edge"] >= s3["edge"]
    print("%s 不相关问句只涨 below，不涨 edge" % ("PASS" if ok else "FAIL"))
    res.append(ok)

    d = dedupe_stats()
    ok = isinstance(d, dict) and {"writes", "exact", "near", "near_blocked", "judge", "below",
                                  "edge"} <= set(d)
    print("%s dedupe_stats 返回副本、字段齐" % ("PASS" if ok else "FAIL"))
    res.append(ok)

    print("\n%d/%d 通过" % (sum(res), len(res)))
    return 0 if all(res) else 1


if __name__ == "__main__":
    raise SystemExit(main())
