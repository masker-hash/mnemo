"""T-1214E：问句原话整串出现在标题里时的加成（policy.title_contain_boost）。

起因：问「记忆库的只读端口」，真答案标题第一句就是问句原文，
却排在两条只沾「只读」两个字的运维长条后面——按词占比算的加成救不了短精确条。
"""
import unittest

from mnemo.storekit import title_contain_mult


class TestTitleContain(unittest.TestCase):
    def test_off_returns_one(self):
        self.assertEqual(title_contain_mult('记忆库的只读端口', '记忆库的只读端口 = 7790', 1.0), 1.0)

    def test_whole_query_in_title(self):
        got = title_contain_mult('记忆库的只读端口', '记忆库的只读端口 = 7790；主服务端口 = 7788', 1.5)
        self.assertEqual(got, 1.5)

    def test_partial_words_dont_count(self):
        # 只沾「只读」两个字的运维条不许拿到加成
        got = title_contain_mult('记忆库的只读端口', 'private｜数据严禁进入只读 MCP 或端点', 1.5)
        self.assertEqual(got, 1.0)

    def test_empty_inputs(self):
        self.assertEqual(title_contain_mult('', '随便一个标题', 1.5), 1.0)
        self.assertEqual(title_contain_mult('问句', '', 1.5), 1.0)

    def test_query_not_at_head_still_counts(self):
        # 「问句 + 值」以外的位置也算：标题后半段带着原话同样认
        got = title_contain_mult('我每天喝多少酒', '喝酒抽烟｜每日都有，但没有量（我每天喝多少酒 无量化记录）', 1.5)
        self.assertEqual(got, 1.5)

    def test_twelve_char_query(self):
        q = '为什么精确去重没生效'
        self.assertEqual(title_contain_mult(q, q + '：灰区那道闸之后没人管', 2.0), 2.0)


if __name__ == '__main__':
    unittest.main()