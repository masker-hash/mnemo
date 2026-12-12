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
"""
import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

STORE = ROOT / "mnemo" / "store.py"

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
    """从 store._init_policy 里取出字面量键（dict(...) 这类非字面量跳过）。"""
    tree = ast.parse(STORE.read_text(encoding="utf-8"))
    found = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "_init_policy":
            for sub in ast.walk(node):
                if isinstance(sub, ast.Assign) and any(
                        isinstance(t, ast.Name) and t.id == "defaults" for t in sub.targets):
                    if isinstance(sub.value, ast.Dict):
                        for k, v in zip(sub.value.keys, sub.value.values):
                            if isinstance(k, ast.Constant) and isinstance(k.value, str):
                                try:
                                    found[k.value] = ast.literal_eval(v)
                                except Exception:
                                    found[k.value] = "<非字面量>"
    return found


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

    check("默认表能被解析出来（>100 个键）", len(d) > 100, "解析到 %d 个键" % len(d))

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
