"""mnemo 库体检：一条命令看体积、行数、状态分布、保留期可删量、死表嫌疑。

只读，不改任何数据（连接上先 PRAGMA query_only=1）。

用法：
    runtime\\python.exe scripts\\ops\\checkup.py data\\mnemo.db
    python scripts/ops/checkup.py /data/mnemo.db

为什么要有它：库"变胖"时最先要回答的三个问题——谁占地方、哪些表只涨不跌、
按现行保留期该删多少——原来分散在三个临时脚本里，每次都要现写 SQL。
这里固定下来，输出可直接贴进交接。
"""
from __future__ import annotations

import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone

KEY_TABLES = ("memory", "memory_history", "oplog", "state_audit", "state_seen",
              "recall_trace", "short_talk", "extract_candidate", "inbox", "edge")

# (表, 时间列, policy 键, 默认天数)
RETENTION = (("oplog", "ts", "oplog.keep_days", 30),
             ("state_audit", "ts", "state_audit.keep_days", 30),
             ("state_seen", "day", "state_seen.keep_days", 90))


def _mb(n: int) -> str:
    return "%.1f MB" % (n / 1048576.0)


def main(path: str) -> int:
    if not os.path.exists(path):
        print("找不到数据库：%s" % path)
        return 2
    print("mnemo 库体检 · %s" % path)
    print("时间 %s" % datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    print("")
    print("【文件】%s" % _mb(os.path.getsize(path)))
    for suf in ("-wal", "-shm"):
        p = path + suf
        if os.path.exists(p):
            print("        %s %s" % (suf, _mb(os.path.getsize(p))))

    con = sqlite3.connect(path)
    con.execute("PRAGMA query_only=1")

    # 1) 体积构成（dbstat 是编译期可选能力，没有就跳过）
    print("")
    print("【谁占地方】")
    try:
        rows = con.execute(
            "SELECT name, SUM(pgsize) AS b FROM dbstat GROUP BY name "
            "ORDER BY b DESC LIMIT 10").fetchall()
        for name, b in rows:
            print("  %-30s %s" % (name, _mb(b or 0)))
        total = con.execute("SELECT SUM(pgsize) FROM dbstat").fetchone()[0]
        print("  %-30s %s" % ("dbstat 合计", _mb(total or 0)))
        free = os.path.getsize(path) - (total or 0)
        if free > 8 * 1048576:
            print("  提示：文件比 dbstat 合计大约 %s，是空闲页，VACUUM 能收回（需停写，慎做）" % _mb(free))
    except Exception as exc:
        print("  dbstat 不可用（%s），只报行数" % exc)

    # 2) 关键表行数
    print("")
    print("【关键表行数】")
    tables = {r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    for t in KEY_TABLES:
        if t not in tables:
            print("  %-22s （不存在）" % t)
            continue
        try:
            n = con.execute("SELECT COUNT(*) FROM %s" % t).fetchone()[0]
            print("  %-22s %d" % (t, n))
        except Exception as exc:
            print("  %-22s 查询失败：%s" % (t, exc))

    # 3) 状态分布：库的"活体"到底多少
    print("")
    print("【状态分布】")
    try:
        for st, n in con.execute(
                "SELECT state, COUNT(*) FROM memory GROUP BY state ORDER BY 2 DESC"):
            print("  %-22s %d" % (st, n))
    except Exception as exc:
        print("  查询失败：%s" % exc)

    # 4) 保留期：按 policy 默认天数算“该删多少”
    print("")
    print("【保留期可删量】")
    now = datetime.now(timezone.utc)
    for tbl, col, key, dflt in RETENTION:
        if tbl not in tables:
            continue
        days = dflt
        try:
            piv = con.execute(
                "SELECT value FROM policy WHERE key=?", (key,)).fetchone()
            if piv:
                days = int(float(str(piv[0]) or dflt))
        except Exception:
            pass
        cutoff = (now - timedelta(days=days)).strftime(
            "%Y-%m-%d" if col == "day" else "%Y-%m-%dT%H:%M:%SZ")
        try:
            oldest = con.execute(
                "SELECT MIN(%s) FROM %s" % (col, tbl)).fetchone()[0]
            n = con.execute(
                "SELECT COUNT(*) FROM %s WHERE %s < ?" % (tbl, col), (cutoff,)).fetchone()[0]
            print("  %-14s 保留 %d 天 | 最早 %-22s | 可删 %d 行" % (tbl, days, oldest, n))
            if n == 0 and oldest and str(oldest) >= cutoff[:len(str(oldest))]:
                print("  %-14s ↳ 没有可删的：库龄还没超过保留期，不要误判成“清理失效”" % "")
        except Exception as exc:
            print("  %-14s 统计失败：%s" % (tbl, exc))

    # 5) 只涨不跌嫌疑：纯日志/缓存表最近还有没有新行
    #    判据只有"最新一行距今多少天"，不做代码侧判断（代码有没有写入点要 grep 才知道）。
    print("")
    print("【只涨不跌嫌疑】")
    for tbl, col in (("state_seen", "day"), ("oplog", "ts")):
        if tbl not in tables:
            continue
        try:
            mx = con.execute("SELECT MAX(%s) FROM %s" % (col, tbl)).fetchone()[0]
        except Exception as exc:
            print("  %-14s 查询失败：%s" % (tbl, exc))
            continue
        if not mx:
            print("  %-14s 空表" % tbl)
            continue
        try:
            d = datetime.strptime(str(mx)[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
            gap = (now - d).days
        except Exception:
            gap = None
        if gap is None:
            verdict = "最新时间解析不了，人工看"
        elif gap == 0:
            verdict = "今天有行"
        elif gap == 1:
            verdict = "昨天是最后一天；今天还没新行就盯一下"
        elif gap < 7:
            verdict = "近几天没新行，继续观察"
        else:
            verdict = "疑似停写（%d 天无新行）：只占空间，是否提前清要人拍板" % gap
        print("  %-14s 最新 %-22s %s" % (tbl, mx, verdict))

    con.close()
    print("")
    print("体检结束。只读，未改动任何数据。")
    return 0


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)
    sys.exit(main(sys.argv[1]))
