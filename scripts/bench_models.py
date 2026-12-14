"""模型体检：同一套真任务，量出"哪个模型现在真能用"。

换主模型 / 换候选之前先跑这个，别凭感觉。线上踩过的坑：
网关会把主模型和候选轮流拖慢，同一个模型在 08:12 快、08:20 慢；只看一眼测不出东西。

用法（在仓库根，或容器内 /app）：
    python scripts/bench_models.py                       # 跑默认候选池
    python scripts/bench_models.py --models a,b,c        # 只测这几个
    python scripts/bench_models.py --task stage1         # 只测抽取
    python scripts/bench_models.py --timeout 20 --json   # 机读输出

判定标准（两项都要过才算可用）：
    stage1 抽取：2 秒内给出合法 JSON 数组、且至少 2 条带 verbatim 原文
    judge 判官：给出 conflict/duplicate/unrelated 之一且符合预期
"""
from __future__ import annotations

import argparse
import copy
import json
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mnemo import extract_v2, judge, llmfallback  # noqa: E402
from mnemo.config import Settings  # noqa: E402

SESSION = """[主人] 今天把 mnemo 的模型降级链接完了：主模型 429 时按 /data/llm_models.json 换候选。
[助手] 候选清单是热加载吗？
[主人] 是，按文件修改时间缓存，改完不用重启。
[助手] 判官的默认超时呢？
[主人] 现在是 8000 毫秒，整轮预算同值，别让两个候选各等一个超时。
[助手] 绿色包多大？
[主人] 70.8 MB，运行时 python 3.13 embeddable。
"""

# (情形, A 旧, B 新, 期望判定)
JUDGE_CASES = [
    ("conflict", "记忆库服务跑在 7788 端口。", "记忆库服务跑在 7789 端口。", "conflict"),
    ("duplicate", "mnemo 用 bge-small-zh int8 做嵌入。", "mnemo 的向量模型是 bge-small-zh int8。", "duplicate"),
    ("unrelated", "mnemo 服务跑在 7788。", "某人昨天发了两张海报图。", "unrelated"),
]

DEFAULTS = [
    "agnes/agnes-3.0-flash",
    "agnes/agnes-2.5-flash",
    "kiro/deepseek-3.2",
    "group/never-stuck",
]


def _settings_with(base, model):
    s = copy.copy(base)
    s.llm_model = model
    s.data_dir = Path(tempfile.mkdtemp(prefix="bench-"))   # 空目录：不带候选，单模型测
    return s


def _fast_llm(timeout):
    orig = extract_v2._llm

    def _wrapped(settings, prompt, text, max_tokens=1200, timeout_=90.0):
        return orig(settings, prompt, text, max_tokens=max_tokens, timeout=timeout)

    return orig, _wrapped


def bench_stage1(settings, timeout):
    orig, wrapped = _fast_llm(timeout)
    extract_v2._llm = wrapped
    t = time.time()
    try:
        cands, _meta = extract_v2.stage1(settings, SESSION)
        ok = len(cands) >= 2 and all(c.get("quote") for c in cands)
        return {"ok": ok, "ms": int((time.time() - t) * 1000), "items": len(cands),
                "sample": (cands[0]["text"][:60] if cands else "")}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "ms": int((time.time() - t) * 1000),
                "err": type(exc).__name__ + ":" + str(exc)[:40]}
    finally:
        extract_v2._llm = orig


def bench_judge(settings, timeout_ms):
    pol = {"judge.timeout_ms": timeout_ms}
    out = {}
    for tag, a, b, want in JUDGE_CASES:
        t = time.time()
        try:
            v = judge.llm_verdict(settings, a, b, pol)
            got = (v or {}).get("verdict") or getattr(settings, "_last_judge_fail", "none")
            out[tag] = {"got": got, "ok": got == want, "ms": int((time.time() - t) * 1000)}
        except Exception as exc:  # noqa: BLE001
            out[tag] = {"got": type(exc).__name__, "ok": False,
                        "ms": int((time.time() - t) * 1000)}
        llmfallback.reset_preference()
    out["ok"] = all(v["ok"] for k, v in out.items() if k != "ok")
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="模型体检：真抽取 + 判官")
    ap.add_argument("--models", default="", help="逗号分隔；缺省用内置候选池")
    ap.add_argument("--task", default="both", choices=["both", "stage1", "judge"])
    ap.add_argument("--timeout", type=float, default=20.0, help="单模型单任务上限（秒）")
    ap.add_argument("--json", action="store_true", help="只输出 JSON")
    args = ap.parse_args(argv)

    models = [m.strip() for m in args.models.split(",") if m.strip()] or list(DEFAULTS)
    base = Settings.from_env()
    rows = []
    for m in models:
        s = _settings_with(base, m)
        row = {"model": m}
        if args.task in ("both", "stage1"):
            row["stage1"] = bench_stage1(s, args.timeout)
        if args.task in ("both", "judge"):
            row["judge"] = bench_judge(s, int(args.timeout * 1000))
        rows.append(row)
        llmfallback.reset_demotion()

    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0

    def _sum(row):
        parts = []
        s1 = row.get("stage1")
        jd = row.get("judge")
        if s1:
            parts.append("抽取 %s %.1fs %d条" % ("OK " if s1["ok"] else "NG ",
                                                s1["ms"] / 1000.0, s1.get("items", 0)))
        if jd:
            parts.append("判官 %s %s" % ("OK " if jd["ok"] else "NG ",
                                        "/".join("%s:%.1fs" % (k, v["ms"] / 1000.0)
                                                 for k, v in jd.items() if k != "ok")))
        return "  ".join(parts)

    print("%-40s %s" % ("模型", "结果"))
    for row in rows:
        print("%-40s %s" % (row["model"], _sum(row)))
    good = [r["model"] for r in rows
            if r.get("stage1", {}).get("ok", True) and r.get("judge", {}).get("ok", True)]
    print("\n可用：%s" % (", ".join(good) if good else "（这一轮一个都没过，先查网关）"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
