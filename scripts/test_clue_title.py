"""问句与标题共用线索词（2026-12-14 T-1214C）—— mnemo/storekit.clue_title_mult。

两条线索词表各自对应尺子上一道失分题（详见 storekit 里的注释）：
- 问「备注」→ 标题带「备注/昵称」的条抬一档（Q47：被「配偶：某某」压）
- 问「怎么算/口径」→ 标题带「怎么算/口径」的条抬一档（Q10：被「下跌日通过率低」压）

七条断言：
1. 问备注 + 标题带昵称：返回 boost。
2. 问备注 + 标题带备注：返回 boost。
3. 问备注 + 标题是姓名事实（无备注/昵称）：1.0，不误伤。
4. 问口径 + 标题带「怎么算」：返回 boost。
5. boost=1.0（默认关）：一律 1.0，与旧行为逐位一致。
6. 两个问句线索都不沾：1.0。
7. 空标题：1.0（不能因为标题为空就抛异常）。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
os.environ.setdefault("MNEMO_DATA_DIR", tempfile.mkdtemp(prefix="mnemo-clue-"))

from mnemo.storekit import clue_title_mult  # noqa: E402

BOOST = 1.8


class ClueTitleMultTest(unittest.TestCase):
    def test_remark_q_nickname_title(self):
        got = clue_title_mult(True, False, "家人 QQ 号与昵称｜我 1765620「面具」；老婆 982519634「Lisa」", BOOST)
        self.assertAlmostEqual(got, BOOST)

    def test_remark_q_remark_title(self):
        got = clue_title_mult(True, False, "备注一览：老婆 Lisa", BOOST)
        self.assertAlmostEqual(got, BOOST)

    def test_remark_q_plain_name_title_not_boosted(self):
        got = clue_title_mult(True, False, "配偶：某某", BOOST)
        self.assertAlmostEqual(got, 1.0, msg="姓名事实不该吃备注线索的加成")

    def test_caliber_q_caliber_title(self):
        got = clue_title_mult(False, True, "选股成交量放大怎么算（量能口径）", BOOST)
        self.assertAlmostEqual(got, BOOST)

    def test_off_by_default(self):
        self.assertAlmostEqual(clue_title_mult(True, True, "家人 QQ 号与昵称", 1.0), 1.0)
        self.assertAlmostEqual(clue_title_mult(True, True, "选股成交量放大怎么算", 0.0), 1.0)

    def test_no_clue_no_boost(self):
        self.assertAlmostEqual(clue_title_mult(False, False, "家人 QQ 号与昵称", BOOST), 1.0)

    def test_empty_title(self):
        self.assertAlmostEqual(clue_title_mult(True, True, "", BOOST), 1.0)


if __name__ == "__main__":
    unittest.main()
