"""写入闸 mnemo/gate.py 的规则层：哪些话进长期库、哪些进待审、哪些丢掉。

为什么值得单测：这个模块决定「用户说的话会不会被记下来」，而且全是纯字符串规则——
规则冲突（比如"带约束词的日志"被当成流水）不会报错，只会让该记的规矩悄悄进待审池。
下面每条断言都对着 gate.py 里写明的口径：

1. 空串 / 只有标点 → drop（empty / empty-core）。
2. 寒暄（「好的」「收到」）→ drop，别浪费库位。
3. 极短无信息（「啊啊啊」）→ drop filler。
4. 带决策词的短句（「以后别用大众点评」）→ keep，不能被"太短"误杀。
5. 事件前缀要剥掉（body_of），判定看的是用户原话。
6. insight 类长描写 → keep；这类天生没数字路径，曾被 flow-like 误判进待审池。
7. 操作日志（日期开头 + 变更词，无约束力）→ inbox changelog。
8. 同样像日志但含约束词（必须/禁止…）→ 不算 changelog，走 keep。
9. 长且没有任何具体信息 → inbox flow-like（留待人工捞，不直接丢）。
10. 短但带工具名/端口 → 不判成寒暄，落 keep（实测误杀样本 SSH可以用ZG）。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from mnemo.gate import body_of, is_changelog, rule_verdict  # noqa: E402


class GateTest(unittest.TestCase):
    def verdict(self, text, kind=""):
        v, score, reason = rule_verdict(text, kind=kind)
        return v, reason

    def test_empty_and_punctuation(self):
        self.assertEqual(self.verdict(""), ("drop", "empty"))
        self.assertEqual(self.verdict("   "), ("drop", "empty"))
        self.assertEqual(self.verdict("，，。"), ("drop", "empty-core"))

    def test_greetings_dropped(self):
        # 短的（好的/收到/谢谢）在 empty-core 就掉了——判定一样是 drop，只是理由更早。
        for g in ("好的", "收到", "谢谢", "晚安"):
            self.assertEqual(self.verdict(g)[0], "drop", g)
        # 4 个字以上的英文寒暄才会走到 greeting 分支（"okay" 归一化后 4 字）
        for g in ("okay", "hello"):
            self.assertEqual(self.verdict(g), ("drop", "greeting"), g)

    def test_filler_dropped(self):
        # 3 个字在 empty-core 就掉了；4~5 个字的空话才走到 filler 分支
        self.assertEqual(self.verdict("啊啊啊")[0], "drop")
        self.assertEqual(self.verdict("啊啊啊啊"), ("drop", "filler"))

    def test_decision_short_kept(self):
        v, _ = self.verdict("以后别用大众点评")
        self.assertEqual(v, "keep", "带决策词的短句被当成流水，规矩就丢了")

    def test_event_prefix_stripped(self):
        self.assertEqual(body_of("[2026-12-14 10:00] 主人说：以后别用大众点评"), "以后别用大众点评")
        # 剥掉前缀后仍按原话判定
        v, _ = self.verdict("[2026-12-14 10:00] 主人说：以后别用大众点评")
        self.assertEqual(v, "keep")

    def test_insight_kept(self):
        text = "印象·米团：说话总是先给结论，再补一两句为什么，不耐烦解释但也不会敷衍。"
        v, reason = self.verdict(text, kind="insight")
        self.assertEqual((v, reason), ("keep", "insight"))

    def test_changelog_to_inbox(self):
        text = "2026-12-14 已上线 0.6.71，部署完成，改了 api.py 和 panel.html"
        self.assertTrue(is_changelog(body_of(text)))
        v, reason = self.verdict(text)
        self.assertEqual((v, reason), ("inbox", "changelog"))

    def test_changelog_with_binding_word_is_not_changelog(self):
        text = "2026-12-14 已上线，以后必须先用 release_check 再打包"
        self.assertFalse(is_changelog(body_of(text)), "含约束词的日志被当成流水，规矩会进待审池")
        v, _ = self.verdict(text)
        self.assertEqual(v, "keep")

    def test_flow_like_to_inbox(self):
        text = ("今天天气真的非常不错，我出去走了走，路上看到不少人遛狗，"
                "心情挺好，回来又睡了会儿午觉，整个人都轻松了不少，晚上准备早点睡。")
        self.assertGreater(len(text), 60)
        v, reason = self.verdict(text)
        self.assertEqual((v, reason), ("inbox", "flow-like"), "长流水必须进待审而不是直接丢")

    def test_short_with_tool_name_kept(self):
        for text in ("SSH可以用ZG", "端口 7788 能通"):
            v, _ = self.verdict(text)
            self.assertEqual(v, "keep", "带工具名/端口的短句被误杀成寒暄：%s" % text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
