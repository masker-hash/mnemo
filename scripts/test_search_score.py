"""检索打分参数 construct：mnemo/search_score.py 的 ScoreMixin._score_params。

为什么只测这一层：下面的 _score_rows 要真库、真向量、真候选行，属于"上线尺子"的活；
而 _score_params 是**纯函数**——只读 policy 和 channels、只预计算词表，
它出错的后果是"某个开关静默失效或突然生效"，召回悄悄变差，没有任何报错。
（历史上 T-1205-66 就踩过：覆盖率词表放进逐条循环，p50 抬 50ms、p95 抬 200ms。）

六条断言：
1. 默认 policy（什么都不开）时不切词：`_cb_terms` / `_tb_terms` 必须是空表。
   这条是性能契约——没开的开关不许付出切词代价。
2. 开了 coverage_boost 才切词，且拿到的就是问句实词。
3. 开了 title_boost 时，3 字以上的词要额外拆出「头两字/尾两字」，且总表不超过 12 个。
   起因 T-281：问「千问通没通」时标题写的是「千问」，原词一个都不沾。
4. policy 里的权重允许是字符串（"0.2"），构造时要能转成 float，不许抛异常。
5. vector 通道的 id 集合要原样记下来（打分靠它区分"这条走没走向量"）。
6. 空问句不许炸。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
os.environ.setdefault("MNEMO_DATA_DIR", tempfile.mkdtemp(prefix="mnemo-score-"))

from mnemo.search_score import ScoreMixin  # noqa: E402

Q = "千问通没通，外部几端接进来了"


def params(policy=None, channels=None, q=Q):
    return ScoreMixin._score_params(object(), q, policy or {}, channels or {})


class ScoreParamsTest(unittest.TestCase):
    def test_default_policy_does_not_cut_terms(self):
        ns = params()
        self.assertEqual(ns._cb_terms, [], "coverage_boost 没开却在切词（T-1205-66 那类性能坑）")
        self.assertEqual(ns._tb_terms, [], "title_boost 没开却在切词")

    def test_coverage_boost_cuts_terms(self):
        ns = params({"coverage_boost": 0.2})
        self.assertTrue(ns._cb_terms, "开了覆盖率加成却没切出词，加成永远不会生效")
        self.assertIn("千问通", ns._cb_terms)

    def test_title_boost_adds_two_char_splits(self):
        ns = params({"title_boost": 0.15})
        self.assertIn("千问通", ns._tb_terms)
        self.assertIn("千问", ns._tb_terms, "3 字以上的词没拆出头两字（T-281：标题只写「千问」时白给不了分）")
        self.assertIn("问通", ns._tb_terms)
        self.assertLessEqual(len(ns._tb_terms), 12, "标题词表没有上限，逐条匹配会变慢")

    def test_string_weights_are_tolerated(self):
        ns = params({"title_boost": "0.2", "coverage_boost": "0.3"})
        self.assertAlmostEqual(ns._tb_w, 0.2)
        self.assertAlmostEqual(ns._cb_w, 0.3)

    def test_vector_ids_recorded(self):
        ns = params(channels={"vector": ["m1", "m2"]})
        self.assertEqual(ns.vec_set, {"m1", "m2"})
        self.assertEqual(params().vec_set, set(), "没给向量通道时不该凭空有 id")

    def test_empty_query_ok(self):
        ns = params({"title_boost": 0.2, "coverage_boost": 0.2}, q="")
        self.assertIsInstance(ns._tb_terms, list)


if __name__ == "__main__":
    unittest.main(verbosity=2)
