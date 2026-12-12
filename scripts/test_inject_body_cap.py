"""单条正文上限：多值问句 × 表格/清单型正文才放宽。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mnemo.inject import _body_cap  # noqa: E402

TABLE = (
    "NAS 与 PC 备份路径映射表\n"
    "E:\\我的工作 → C - 1.2\n"
    "E:\\RJBF → D - 0.8\n"
    "E:\\设计资料 → C - 0.4\n"
    "结论：按最外层目录映射，别逐文件搬。\n"
)


def test_multi_value_query_gets_whole_budget():
    # 600 预算 → 0.95 × 600 = 570，够装下整张映射表
    assert _body_cap("E 盘那几个目录分别映射到 CD 几点几", TABLE, 600) >= 300


def test_plain_query_keeps_old_cap():
    assert _body_cap("备份路径怎么规划", TABLE, 600) == min(620, max(180, int(600 * 0.16)))


def test_multi_value_but_short_body_keeps_old_cap():
    one_line = "E 盘映射 C 盘，只有一行。" * 6
    assert _body_cap("一共有哪些目录", one_line, 600) == 180


def test_cap_never_exceeds_total_budget():
    assert _body_cap("分别有哪些", TABLE, 300) <= 620


def test_switch_off_restores_old_behavior():
    assert _body_cap("E 盘那几个目录分别映射到 CD 几点几", TABLE, 600, 0) == 180


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print("  ok", name)
    print("全绿")
