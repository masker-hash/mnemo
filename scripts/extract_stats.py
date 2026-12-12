# -*- coding: utf-8 -*-
"""夜跑趋势表：读 <data>/extract_nightly_stats.jsonl，打印最近几次与累计。

用法：
    python scripts/extract_stats.py            # 全部
    python scripts/extract_stats.py --days 7   # 只算最近 7 天
    python scripts/extract_stats.py --json     # 吐原始行，方便二次处理

为什么要有：抽取链跑了半个月，但「一晚抽多少 / 判官砍掉多少 / 真进库几条」一直是
手工统计。统计不落盘，就没法回答"加参数之后变好了没有"，也没法在召回率测量之外
看长期趋势。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta

DEFAULT_NAME = "extract_nightly_stats.jsonl"


def stats_path(data_dir: str = "") -> str:
    base = data_dir or os.environ.get("MNEMO_DATA_DIR", "")
    if not base:
        return ""
    return os.path.join(base, DEFAULT_NAME)


def load(path: str, days: int = 0) -> list:
    if not path or not os.path.exists(path):
        return []
    rows = []
    floor = datetime.now() - timedelta(days=days) if days else None
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except Exception:
                continue
            if floor is not None:
                try:
                    if datetime.fromisoformat(str(row.get("at", ""))[:19]) < floor:
                        continue
                except Exception:
                    continue
            rows.append(row)
    return rows


def summarize(rows: list) -> dict:
    agg = {"runs": len(rows), "sessions": 0, "cand": 0, "add": 0, "dropped": 0,
           "saved": 0, "promoted": 0, "dup_skipped": 0, "merged": 0, "took_s": 0,
           "probe_runs": 0, "probe_drop": 0}
    for r in rows:
        for k in ("sessions", "cand", "add", "dropped", "saved"):
            agg[k] += int(r.get(k) or 0)
        pr = r.get("promote") or {}
        for src, dst in (("promoted", "promoted"), ("dup_skipped", "dup_skipped"), ("merged", "merged")):
            agg[dst] += int(pr.get(src) or 0)
        agg["took_s"] += round(float(r.get("took_all_ms") or 0) / 1000.0)
        n = int(r.get("probe_n") or 0)
        if n:
            agg["probe_runs"] += 1
            if int(r.get("probe_hit1") or 0) < n - 1:
                agg["probe_drop"] += 1
    agg["add_rate"] = round(agg["add"] / agg["cand"] * 100.0, 1) if agg["cand"] else 0.0
    return agg


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default="")
    ap.add_argument("--days", type=int, default=0)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()

    path = stats_path(a.data_dir)
    rows = load(path, a.days)
    if not rows:
        print("没有记录：%s" % (path or "（未设置 MNEMO_DATA_DIR，也没给 --data-dir）"))
        return 0
    if a.json:
        for r in rows:
            print(json.dumps(r, ensure_ascii=False))
        return 0

    print("%-19s %4s %5s %4s %4s %5s %6s %6s %6s %5s %5s %6s" %
          ("时间", "会话", "候选", "ADD", "新轮", "跳过", "存候选", "进库", "并/重", "窗", "体检", "耗时s"))
    for r in rows:
        pr = r.get("promote") or {}
        pb = "%s/%s" % (r.get("probe_hit1", "-"), r.get("probe_n", "-")) if r.get("probe_n") else "-"
        print("%-19s %4s %5s %5s %5s %5s %6s %6s %6s %5s %5s %6s" % (
            str(r.get("at", ""))[:19], r.get("sessions", 0), r.get("cand", 0),
            r.get("add", 0), r.get("new_turns", 0), r.get("skipped_sessions", 0),
            r.get("saved", 0),
            pr.get("promoted", 0), "%s/%s" % (pr.get("merged", 0), pr.get("dup_skipped", 0)),
            r.get("window", 0), pb, round(float(r.get("took_all_ms") or 0) / 1000.0)))
    s = summarize(rows)
    print("\n累计 %d 次：候选 %d（ADD %d，%.1f%%）· 判官砍 %d · 存候选 %d · 进库 %d · 合并 %d · 判重跳过 %d · 共 %ds"
          % (s["runs"], s["cand"], s["add"], s["add_rate"], s["dropped"], s["saved"],
             s["promoted"], s["merged"], s["dup_skipped"], s["took_s"]))
    if s["probe_runs"]:
        print("体检：%d 次有探针，其中掉分（hit1 < n-1）%d 次" % (s["probe_runs"], s["probe_drop"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
