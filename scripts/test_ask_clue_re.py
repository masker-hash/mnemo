"""问法线索扩写（2026-12-14 T-1214B）—— mnemo/storekit.py 的两条问句线索正则。

为什么单独立一条：尺子 11 道失分里，Q7「怎样避免密码弄丢」与 Q39「只读门一直显示不健康，
是不是坏了」两题的答案条都在第 3 名、分数贴得很近（差 0.02~0.03），
差别只在「问句说的是什么活儿」：
- Q7 是**预防型求助**（怎样避免…），要的是规矩条（标题「账号密码一律不入记忆库」），
  却被「六组邮箱配过应用专用密码」这条事实压；
- Q39 是**诊断型求助**（是不是坏了），要的是病历结论（标题「…探错了端口（已修）」），
  却被「只读端口 = 7790」这条现状事实压。
两条都是「问句 ↔ 标题」的对位线索，现有 BAN_Q_RE / FIX_Q_RE 不认这两种说法，
所以扩写正则，让已有的 ban_q_title_boost / fixhow_q_title_boost 能吃到。

八条断言（只测正则命中，不测打分，打分要连库，属于尺子的活）：
1. 「怎样避免密码弄丢」命中 BAN_Q_RE。
2. 「怎么防止重复写入」命中 BAN_Q_RE。
3. 「要不要提醒我」命中 BAN_Q_RE。
4. 「能不能改端口」仍命中（旧行为不退）。
5. 「只读门一直显示不健康，是不是坏了」命中 FIX_Q_RE。
6. 「风扇转速不正常」命中 FIX_Q_RE。
7. 「怎么办」仍命中（旧行为不退）。
8. 不涉事的问句不误伤：「今天天气怎么样」「我老婆备注成什么」都不该命中这两条。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
os.environ.setdefault("MNEMO_DATA_DIR", tempfile.mkdtemp(prefix="mnemo-askclue-"))

from mnemo.storekit import BAN_Q_RE, FIX_Q_RE, BAN_TITLE_RE, FIX_TITLE_RE  # noqa: E402


class AskClueReTest(unittest.TestCase):
    def test_prevent_q_hits_ban(self):
        self.assertTrue(BAN_Q_RE.search("怎样避免密码弄丢"))

    def test_prevent_q_variant_hits_ban(self):
        self.assertTrue(BAN_Q_RE.search("怎么防止同一条被重复写进去"))

    def test_should_remind_q_hits_ban(self):
        self.assertTrue(BAN_Q_RE.search("装的软件默认往 C 盘写 要不要提醒我"))

    def test_old_ban_q_still_hits(self):
        self.assertTrue(BAN_Q_RE.search("只读门能不能改端口"))

    def test_broken_q_hits_fix(self):
        self.assertTrue(FIX_Q_RE.search("只读门一直显示不健康 是不是坏了"))

    def test_abnormal_q_hits_fix(self):
        self.assertTrue(FIX_Q_RE.search("机箱风扇转速不正常"))

    def test_old_fix_q_still_hits(self):
        self.assertTrue(FIX_Q_RE.search("记忆库连不上怎么办"))

    def test_no_false_positive(self):
        for q in ("今天天气怎么样", "我老婆在你那儿备注成什么", "我血压怎么样"):
            self.assertFalse(BAN_Q_RE.search(q), msg="BAN_Q_RE 误命中：" + q)
            self.assertFalse(FIX_Q_RE.search(q), msg="FIX_Q_RE 误命中：" + q)

    def test_title_res(self):
        self.assertTrue(BAN_TITLE_RE.search("账号密码一律不入记忆库"))
        self.assertTrue(BAN_TITLE_RE.search("插件动 C 盘先报告再问搬"))
        self.assertTrue(FIX_TITLE_RE.search("只读门的健康探针探错了端口（已修）"))


if __name__ == "__main__":
    unittest.main()
