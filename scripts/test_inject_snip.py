"""正文取窗：数值/结论优先 vs 头部截断。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mnemo.inject import _clip_lines  # noqa: E402

DOC = (
    "人体工学书桌笔记。\n"
    "背景：家里桌子 60cm 深，坐着腰疼。\n"
    "查资料：显示器上沿与视线平齐，键盘高度 72cm 比较合适，椅子坐深 45cm。\n"
    "结论：先买升降桌，桌面 140×70cm，预算 2000 元以内。\n"
    "后续再补：桌下走线、护眼灯位置。\n"
)


def test_value_sentence_wins():
    piece = _clip_lines(DOC, "人体工学书桌高度多少合适", 120)
    assert "72cm" in piece, piece


def test_conclusion_sentence_wins():
    piece = _clip_lines(DOC, "书桌买什么尺寸预算多少", 120)
    assert ("140×70" in piece) or ("2000" in piece), piece


def test_short_text_untouched():
    assert _clip_lines("短句一条。", "随便问", 120) == "短句一条。"


def test_no_signal_falls_back_to_head():
    doc = "甲。乙。丙。" * 30
    piece = _clip_lines(doc, "完全无关的问句", 60)
    assert piece.startswith("甲"), piece


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print("  ok", name)
    print("全绿")
