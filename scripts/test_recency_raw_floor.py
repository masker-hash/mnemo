"""原话条不吃满额时近折价（2026-12-14 T-1214A）—— mnemo/decay.py 的 recency_factor。

为什么单独立一条：时近档位是「多久没被用到就折多少」，它假定"越久越不重要"。
这个假定对提炼稿成立，对**带原话的条**不成立——主人三个月前亲口说的那句，
不会因为没人问就不真了。参考 anima-brain：原始证据层不按新近度降权。

六条断言：
1. 带 raw、200 天没动：从 0.5 抬到 0.9（地板生效）。
2. 不带 raw、200 天没动：仍是 0.5（地板只管原话条）。
3. floor=1.0：原话完全不折。
4. floor=0：回到 12-05 的纯档位行为（0.5），这层地板可关。
5. 从没被访问过（无 last_access_at）：0.95 > 0.9，地板不反向压低它。
6. 豁免不受影响：strength 里 kind=rule 仍是 1.0；传非 dict 仍是 1.0。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
os.environ.setdefault("MNEMO_DATA_DIR", tempfile.mkdtemp(prefix="mnemo-recency-"))

from mnemo.decay import recency_factor  # noqa: E402

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
OLD = (NOW - timedelta(days=200)).isoformat()


def row(**kw):
    base = {"id": "mem_x", "kind": "fact", "scope": "ops", "pinned": 0,
            "last_access_at": OLD, "created_at": OLD, "retention": 1.0}
    base.update(kw)
    return base


class RecencyRawFloorTest(unittest.TestCase):
    def test_raw_old_row_floored(self):
        got = recency_factor(row(raw="主人原话：铸铁锅别用洗洁精"), {}, NOW)
        self.assertAlmostEqual(got, 0.9, places=6, msg="带原话的旧条应被地板抬到 0.9")

    def test_no_raw_old_row_still_decays(self):
        got = recency_factor(row(), {}, NOW)
        self.assertAlmostEqual(got, 0.5, places=6, msg="不带原话的旧条应保持 0.5")

    def test_floor_one_means_no_decay(self):
        got = recency_factor(row(raw="原话"), {"recency_raw_floor": 1.0}, NOW)
        self.assertAlmostEqual(got, 1.0, places=6)

    def test_floor_zero_restores_old_behavior(self):
        got = recency_factor(row(raw="原话"), {"recency_raw_floor": 0}, NOW)
        self.assertAlmostEqual(got, 0.5, places=6)

    def test_unseen_row_not_pushed_down(self):
        r = row(raw="原话")
        r["last_access_at"] = ""
        got = recency_factor(r, {}, NOW)
        self.assertAlmostEqual(got, 0.95, places=6, msg="未访问条 0.95 不该被 0.9 地板压低")

    def test_exemptions_unchanged(self):
        self.assertAlmostEqual(recency_factor(row(raw="原话", kind="rule"), {}, NOW), 1.0)
        self.assertAlmostEqual(recency_factor("not-a-dict", {}, NOW), 1.0)


if __name__ == "__main__":
    unittest.main()
