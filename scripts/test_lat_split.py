# -*- coding: utf-8 -*-
"""检索体检分池（human / scaffold / by_client）的回归测试。

背景（2026-12-13，接手第一刀）：线上 p95 从 13:00 的 573ms 抬到 21:42 的 1721ms。
翻容器日志发现 12 条慢检索全是成串的批跑：21:30–21:31 那串 client=pc（本机
Python-urllib 打的评测脚本）、17:32 那串同样十几连发；真实回话的 persona 是零散单发。
200 次环形窗里混进一次三十连发，p95 就再也回不到真实水位。

这里守住四件事：
1. 老的字段（calls/slow/avg_ms/p50_ms/p95_ms/max_ms/conc）一个不少，仍是总盘；
2. human 池只收真在用的端，scaffold 池收回放/评测/自测（smoke-test、chain-probe、
   replay:* 这些），两池 n 相加等于总盘；
3. by_client 能看出是哪个端在拖（按次数排序、带各自 p50/p95）；
4. gated 不传端名也能跑，只落进总盘，不会抛异常。

跑法：python scripts/test_lat_split.py
"""
import sys
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mnemo.api_client import make_client_names          # noqa: E402
from mnemo.storekit import is_scaffold_client           # noqa: E402


def _settings():
    return SimpleNamespace(client_allowlist="", client_ip_map="",
                           client_strict=False, write_rate_per_sec=8.0)


def _fail(msg):
    print("FAIL:", msg)
    return 1


def main() -> int:
    # 0) 口径本身：自测/探测端名必须判成 scaffold，真在用的端名不能误伤
    for c in ("smoke-test", "chain-probe", "replay:dsh", "eval-01", "probe-x"):
        if not is_scaffold_client(c):
            return _fail(f"{c} 应判成 scaffold")
    for c in ("persona", "doubao", "pc", "workbench"):
        if is_scaffold_client(c):
            return _fail(f"{c} 不该判成 scaffold")

    ns = make_client_names(_settings())

    # 1) 没有端名也要能跑（MCP 内部调用就常常不带）
    ns.gated(lambda: 0)

    # 2) 人真的在等：persona 单发几次
    for _ in range(5):
        ns.gated(lambda: time.sleep(0.002), "persona")
    # 3) 脚本批跑：smoke-test 连发几次，其中一次明显慢
    for i in range(4):
        ns.gated(lambda: time.sleep(0.05 if i == 0 else 0.002), "smoke-test")

    s = ns.lat_snapshot()

    # 老字段不能少，且仍是总盘
    for k in ("calls", "busy", "slow", "avg_ms", "p50_ms", "p95_ms", "max_ms", "conc"):
        if k not in s:
            return _fail(f"老字段 {k} 丢了")
    if s["calls"] != 10:
        return _fail(f"总盘 calls 应为 10，实际 {s['calls']}")

    # 分池：三条 human（persona×5 + 没端名那次）与四条 scaffold（smoke-test×4）
    if s["human"]["n"] != 6:
        return _fail(f"human 应为 6，实际 {s['human']['n']}")
    if s["scaffold"]["n"] != 4:
        return _fail(f"scaffold 应为 4，实际 {s['scaffold']['n']}")
    if s["human"]["n"] + s["scaffold"]["n"] != s["calls"]:
        return _fail("两池 n 相加不等于总盘")
    if not (s["scaffold"]["max_ms"] >= 40):
        return _fail(f"scaffold 的最大耗时没记到那次 50ms：{s['scaffold']['max_ms']}")

    # 按端名：persona 与 smoke-test 都要在，且次数对得上
    m = {row["client"]: row for row in s["by_client"]}
    if "persona" not in m or m["persona"]["n"] != 5:
        return _fail(f"by_client 里 persona 次数不对：{m.get('persona')}")
    if "smoke-test" not in m or m["smoke-test"]["n"] != 4:
        return _fail(f"by_client 里 smoke-test 次数不对：{m.get('smoke-test')}")
    if "p95_ms" not in m["persona"]:
        return _fail("by_client 缺 p95_ms")

    print("OK: 分池、端名桶、老字段都对；human=%d scaffold=%d calls=%d"
          % (s["human"]["n"], s["scaffold"]["n"], s["calls"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
