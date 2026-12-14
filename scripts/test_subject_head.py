"""T-1214D：问句主语 vs 标题开头主语（policy.subject_head_boost）。

只测判据本身，不碰检索链路。两道真实题面来自 63 题尺子：
  Q56「我的QQ昵称是什么」/ Q47「我老婆在你那儿备注成什么」。
"""

import unittest

from mnemo.storekit import subject_head_mult


class SubjectHeadTest(unittest.TestCase):
    def test_off_is_noop(self):
        # 1.0 表示这层关着，任何组合都必须原样返回 1.0（关掉时与旧行为逐位一致）
        self.assertEqual(subject_head_mult("我的QQ昵称是什么", "我的 QQ 昵称是什么", 1.0), 1.0)
        self.assertEqual(subject_head_mult("我的QQ昵称是什么", "我的 QQ 昵称是什么", 0.9), 1.0)

    def test_q56_my_nickname_beats_other_subject(self):
        q = "我的QQ昵称是什么"
        mine = "我的 QQ 昵称是什么｜1765620 昵称「面具」"
        other = "某人的 QQ 昵称是什么｜1763425 昵称「某人」"
        self.assertEqual(subject_head_mult(q, mine, 1.6), 1.6)
        # 主语不同，一个字都不该动
        self.assertEqual(subject_head_mult(q, other, 1.6), 1.0)

    def test_q47_wife_not_spouse_name(self):
        q = "我老婆在你那儿备注成什么"
        self.assertEqual(subject_head_mult(q, "老婆的信息与权限边界", 1.5), 1.5)
        self.assertEqual(subject_head_mult(q, "配偶：某某", 1.5), 1.0)

    def test_persona_subject(self):
        self.assertEqual(subject_head_mult("某人的QQ昵称是什么", "某人的 QQ 昵称是什么", 1.5), 1.5)
        self.assertEqual(subject_head_mult("某人的QQ昵称是什么", "我的 QQ 昵称是什么", 1.5), 1.0)

    def test_bare_wo_does_not_trigger(self):
        # 裸「我」不是主语词：库里以「我」开头的标题太多，放进来会误抬一片
        self.assertEqual(subject_head_mult("我在哪上班", "我的工作单位是豆包", 1.5), 1.0)
        self.assertEqual(subject_head_mult("我在哪上班", "我上班在成都天府三街", 1.5), 1.0)

    def test_empty_inputs(self):
        self.assertEqual(subject_head_mult("", "我的 QQ 昵称", 1.5), 1.0)
        self.assertEqual(subject_head_mult("我的QQ昵称", None, 1.5), 1.0)


if __name__ == "__main__":
    unittest.main()
