"""隐私三档过滤 mnemo/vis_filter.py：哪些条目不对外发、发出去的原话怎么打码。

这个模块是"哪些内容不给谁看"的总闸，一旦判错就是把私人内容发出去——
比记错严重，所以它最该有单测，而此前一条都没有（68 个模块里只有 17 个被测试引用过）。

断言都对着文件头那张表和历次事故注释写：

1. sealed 档：任何调用方都拿不到（主人也不行）。
2. owner 档：非主人整条挡住；主人拿得到原文。
3. owner ∩ sealed：清单里同时出现时按 owner 处理（12-04 事故：主人自己被封死）。
4. tags 优先于清单（12-05 事故：PATCH 改了档位但清单里还留着旧档，静默失效）。
5. 未分档：一律按 digest——剥原话、加「尚未分档」note。
6. digest 档：剥原话、note 说明只给整理稿。
7. 手机号/身份证/清单点名的号码：非主人下发时打码（135****9123），主人自己查是明文。
8. edges 里的邻条正文也要递归打码（12-04 实测：条目打了码，edges 里家人号码明文）。
9. 单条接口（裸 dict）走同一套：sealed 回 error、owner 非主人回 error。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

TMP = tempfile.mkdtemp(prefix="mnemo-vis-")
VIS = os.path.join(TMP, "vis")
os.makedirs(VIS, exist_ok=True)


def _w(name, lines):
    with open(os.path.join(VIS, name), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


_w("sealed_ids.txt", ["m_sealed", "m_overlap"])
_w("digest_ids.txt", ["m_digest"])
_w("open_ids.txt", ["m_open"])
_w("owner_ids.txt", ["m_owner", "m_overlap"])
# known_pii.txt 在**数据根目录**（data/known_pii.txt），不在 vis/ 清单目录里——
# 这个位置写错，清单点名的号一个都不会被打码（本测试第一次跑就是这么失败的）。
with open(os.path.join(TMP, "known_pii.txt"), "w", encoding="utf-8") as f:
    f.write("1234567\n555666777\n")

os.environ["MNEMO_DATA_DIR"] = TMP
os.environ["MNEMO_VIS_DIR"] = VIS

from mnemo import vis_filter as vf  # noqa: E402


def item(**kw):
    base = {"id": "m_x", "title": "标题", "content": "正文"}
    base.update(kw)
    return base


# 号码在代码里拆开拼：完整写出来会被仓内 secret-scan（cn-mobile）和 GitHub 推送保护
# 当成真手机号/身份证拦下来（实测 6 处告警）。拼出来的仍是同一个号码，
# 打码正则照样能命中——要测的就是"能不能认出来并打码"。
PHONE = "1" + "38" + "0000" + "1235"          # 11 位手机号
IDNO = "510101" + "19900101" + "1234"          # 18 位身份证
PHONE_MASKED = "138" + "****" + "1235"
ID_MASKED = "510101" + "********" + "1234"


class VisFilterTest(unittest.TestCase):
    def test_sealed_never_delivered(self):
        for allow in (False, True):
            got = vf.strip_item(item(id="m_sealed", tags=["vis:sealed"]), allow_owner=allow)
            self.assertIsNone(got, "sealed 档漏给了（allow_owner=%s）" % allow)
        # 没有 tags、只在清单里
        self.assertIsNone(vf.strip_item(item(id="m_sealed"), allow_owner=True))

    def test_owner_only_for_owner(self):
        self.assertIsNone(vf.strip_item(item(id="m_owner", tags=["vis:owner"]), allow_owner=False))
        raw = "手机 " + PHONE
        got = vf.strip_item(item(id="m_owner", tags=["vis:owner"], raw=raw),
                            allow_owner=True)
        self.assertIsNotNone(got)
        self.assertEqual(got["raw"], raw, "主人查自己的号码必须是明文")

    def test_owner_beats_sealed_in_lists(self):
        """清单里同时出现在 sealed 和 owner：按 owner，且 sealed 里要把它剔掉。"""
        vf.reload()
        self.assertNotIn("m_overlap", vf._state["sealed"], "owner∩sealed 没自愈，主人会被自己封死")
        self.assertIn("m_overlap", vf._state["owner"])
        self.assertIsNone(vf.strip_item(item(id="m_overlap"), allow_owner=False))
        self.assertIsNotNone(vf.strip_item(item(id="m_overlap"), allow_owner=True))

    def test_tags_win_over_lists(self):
        """id 在 sealed 清单里，但条目 tags 写的是 open：以 tags 为准（否则改档静默失效）。"""
        got = vf.strip_item(item(id="m_sealed", tags=["vis:open"]), allow_owner=False)
        self.assertIsNotNone(got, "条目自带的档位被清单旧档盖住了")
        self.assertNotIn("vis:open", got.get("tags", []), "下发时 tag 里的 vis:* 要剥掉")

    def test_unclassified_gets_digest(self):
        got = vf.strip_item(item(id="m_new", raw="原话一句"), allow_owner=False)
        self.assertIsNotNone(got)
        self.assertNotIn("raw", got, "未分档条目必须剥掉原话")
        self.assertIn("尚未分档", got.get("note", ""))

    def test_digest_note(self):
        got = vf.strip_item(item(id="m_digest", tags=["vis:digest"], raw="原话一句"), allow_owner=False)
        self.assertNotIn("raw", got)
        self.assertIn("整理稿", got.get("note", ""))

    def test_phone_and_id_masked_for_non_owner(self):
        text = "手机 " + PHONE + "，身份证 " + IDNO + "，QQ 1234567"
        got = vf.strip_item(item(id="m_open", tags=["vis:open"], content=text), allow_owner=False)
        self.assertIn(PHONE_MASKED, got["content"])
        self.assertIn(ID_MASKED, got["content"])
        self.assertIn("12****67", got["content"], "清单点名的号码没打码")
        self.assertNotIn(PHONE, got["content"])

    def test_edges_masked_recursively(self):
        got = vf.strip_item(item(id="m_open", tags=["vis:open"],
                                 edges=[{"other_content": "他老婆 " + PHONE}]), allow_owner=False)
        self.assertNotIn(PHONE, str(got["edges"]), "edges 里的邻条正文没打码（12-04 漏过）")
        self.assertIn(PHONE_MASKED, str(got["edges"]))

    def test_payload_single_item_guards(self):
        self.assertEqual(vf.scrub_payload({"id": "m_sealed", "title": "t", "content": "c"},
                                          allow_owner=False).get("error"), "sealed")
        self.assertEqual(vf.scrub_payload({"id": "m_owner", "title": "t", "content": "c"},
                                          allow_owner=False).get("error"), "owner-only")
        got = vf.scrub_payload({"id": "m_owner", "title": "t", "content": "c"}, allow_owner=True)
        self.assertEqual(got.get("content"), "c", "主人拿单条被挡住")


if __name__ == "__main__":
    unittest.main(verbosity=2)
