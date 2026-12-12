"""时间戳解析要宽容：解析失败会让衰减静默停止（days_since 兜成 0 天）。"""
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mnemo.decay import _parse, days_since, later_iso  # noqa: E402

NOW = datetime(2026, 12, 13, tzinfo=timezone.utc)


def test_canonical():
    d = _parse("2026-12-11T16:24:56Z")
    assert d.tzinfo is not None and d.year == 2026 and d.hour == 16


def test_space_separated_sql_datetime():
    # SQL datetime() 写回的形状：空格分隔、无时区
    d = _parse("2025-12-11 16:24:56")
    assert d is not None and d.tzinfo == timezone.utc
    days = days_since("2025-12-11 16:24:56", NOW)
    assert 365 <= days <= 368, days   # 跨年 + 时区换算，允许 ±1 天余量


def test_iso_with_offset_and_micros():
    d = _parse("2026-12-12T08:15:00.123456+08:00")
    assert d is not None and d.utcoffset().total_seconds() == 8 * 3600


def test_date_only():
    d = _parse("2026-12-11")
    assert d is not None and d.hour == 0


def test_garbage_stays_zero():
    assert _parse("not-a-time") is None
    assert days_since("not-a-time", NOW) == 0.0


def test_later_iso_normalizes():
    # 空格格式其实更晚，但字符串比较会选错；现在按解析结果取最晚并统一格式
    got = later_iso("2025-12-11 16:24:56", "2025-11-26T12:49:15Z")
    assert got == "2025-12-11T16:24:56Z", got


def test_later_iso_empty():
    assert later_iso(None, "", None) is None


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print("  ok", name)
    print("全绿")
