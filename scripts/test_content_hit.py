"""内容级判分的字面法：稀有窗口命中、问句窗口排除、稀有度分档。"""
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from content_hit import match_reason  # noqa: E402


def _db(rows):
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE memory (id TEXT, state TEXT, title TEXT, content TEXT)")
    for i, (title, content, state) in enumerate(rows):
        con.execute("INSERT INTO memory VALUES (?,?,?,?)", ("m%d" % i, state, title, content))
    con.commit()
    return con


def test_rare_window_hits():
    con = _db([("Nova 5 手机", "家里手机是Nova5。", "active")])
    assert match_reason(con, [("Nova 5 手机", "家里手机是Nova5。")],
                        "他用的手机是nova5", 3, "我现在用的手机是哪款")


def test_common_window_not_rare():
    rows = [("手机是Nova5", "", "active")] * 6
    con = _db(rows)
    # 同样窗口在全库出现 6 次 > cap 3 → 不够稀有，不算证据
    assert match_reason(con, [("手机是Nova5", "")], "手机是nova5", 3, "") == ""


def test_number_evidence():
    con = _db([("小艾机器号", "机器号 778899", "active")])
    why = match_reason(con, [("小艾机器号", "机器号 778899")],
                       "小艾 778899", 3, "小艾那个机器号是多少")
    assert why and "778899" in why, why


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print("  ok", name)
    print("全绿")
