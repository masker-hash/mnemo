# -*- coding: utf-8 -*-
"""policy 键"登记一致性"的回归测试。

背景（2026-12-13）：线上 `/v1/policy` 有 210 个键，但用 ast 扫代码发现 13 个键
**代码一直在读、默认表里却没登记**。后果很具体：`PUT /v1/policy/<key>` 回
`400 unknown policy key` —— 代码里有开关，手上却开不了/关不掉，
而它仍靠 fallback 默认值在参与打分（比如 `scene_open_w`、`lowinfo_*_w`）。
这是"上线了但等于没上"的一种，比死键更隐蔽：死键没人读，这种读了却不让人调。

0.6.26 已把这 13 个键补进 `store._init_policy` 的默认表，值等于代码里的 fallback。
本测试守两件事：
1. 这 13 个键必须还在默认表里（别被谁清理时顺手删了）；
2. 它们在源码里必须真的被读（防止登记了却没人用，变成新的死键）。

跑法：python scripts/test_policy_registered.py
0.6.28 起默认表搬到 `mnemo/policy_defaults.py`（store.py 从 1209 行降到 728 行），
本测试随之改成从那张表导入，而不是去解析 `store._init_policy` 的源码；另外加一项
"store 必须真的在用 DEFAULT_POLICY"，防止有人把表又抄回去变成两份。
"""
import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

STORE = ROOT / "mnemo" / "store.py"
DEFAULTS_PY = ROOT / "mnemo" / "policy_defaults.py"

from mnemo.policy_defaults import DEFAULT_POLICY  # noqa: E402

# 键 -> 期望默认值（必须与代码里的 fallback 一致；改了 fallback 要同步改这里）
REQUIRED = {
    "profile.prepend_min_conf_strong": 0.70,
    "profile.head_subject_gate": 1.0,
    "profile.howto_demote": "on",
    "profile.direct_min_score_asked": 3.0,
    "scene_open_w": 0.6,
    "like.title_weight": 0.8,
    "lowinfo_vector_w": 0.35,
    "lowinfo_like_w": 0.5,
    "lowinfo_fts_w": 1.4,
    "lowinfo_cont_w": 1.3,
    "dedupe.exact_always": "on",
    "extract.promote_min_chars": 8,
    "grow_cluster_max": 10,
}


def policy_dict_keys() -> dict:
    """默认表以 `policy_defaults.py` 为准（非字面量值标成占位符，不参与比对）。"""
    return dict(DEFAULT_POLICY)


def read_occurrences() -> str:
    blob = []
    for p in (ROOT / "mnemo").rglob("*.py"):
        if "bench_site" in str(p):
            continue
        try:
            blob.append(p.read_text(encoding="utf-8"))
        except UnicodeDecodeError:
            pass
    return "\n".join(blob)


def main() -> int:
    res = []
    d = policy_dict_keys()

    def check(name, ok, detail=""):
        res.append((name, ok, detail))

    check("默认表能被解析出来（>200 个键）", len(d) > 200, "解析到 %d 个键" % len(d))
    # 防止默认表被抄回 store.py 变成两份：store 必须 import 那张表
    src_store = STORE.read_text(encoding="utf-8")
    check("store.py 用的是 policy_defaults.DEFAULT_POLICY",
          "from .policy_defaults import DEFAULT_POLICY" in src_store
          and "defaults = dict(DEFAULT_POLICY)" in src_store)
    check("policy_defaults.py 里只有一张表（没有第二份字面量字典）",
          DEFAULTS_PY.read_text(encoding="utf-8").count("DEFAULT_POLICY: dict") == 1)

    # 0.6.31：文件头那张"域索引"是生成的注释，键数必须与真表一致——表改了不同步刷新，
    # 索引就会开始骗人（"共 200 键"而实际 212），比没有索引更糟。
    import re
    txt = DEFAULTS_PY.read_text(encoding="utf-8")
    m = re.search(r"# 共 (\d+) 键、(\d+) 个前缀", txt)
    check("域索引存在", bool(m))
    if m:
        check("域索引的键数与真表一致", int(m.group(1)) == len(d),
              "索引 %s / 实际 %d" % (m.group(1), len(d)))
        prefixes = {k.split(".")[0] for k in d}
        check("域索引的前缀数与真表一致", int(m.group(2)) == len(prefixes),
              "索引 %s / 实际 %d" % (m.group(2), len(prefixes)))

    src = read_occurrences()
    for k, want in REQUIRED.items():
        got = d.get(k, "<缺失>")
        ok = got == want
        check("已登记 %s == %r" % (k, want), ok, "实际 %r" % (got,))
        check("源码里真的在读 %s" % k, k in src, "" if k in src else "源码 0 次出现")

    fail = 0
    for name, ok, detail in res:
        print(("[OK]  " if ok else "[FAIL]") + " " + name + (("  " + detail) if detail else ""))
        if not ok:
            fail += 1
    print("\n%d 项，失败 %d 项" % (len(res), fail))
    return 1 if fail else 0


if __name__ == "__main__":
    sys.exit(main())
