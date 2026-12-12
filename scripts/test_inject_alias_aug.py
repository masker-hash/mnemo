"""inject 的 alias 补词：只追加、只在"我"句、最多两个、异常不炸。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mnemo.inject import _alias_augment  # noqa: E402


class _DB:
    def __init__(self, rows, boom=False):
        self.rows = rows
        self.boom = boom

    def q(self, sql):
        if self.boom:
            raise RuntimeError("db down")
        return self.rows


class _Store:
    def __init__(self, rows, boom=False):
        self.db = _DB(rows, boom)


ROWS = [
    {"term": "爱人", "canonical": "配偶"},
    {"term": "媳妇", "canonical": "配偶"},
    {"term": "体重多少斤", "canonical": "体重"},
    {"term": "斤", "canonical": "体重"},
    {"term": "备份", "canonical": "备份方案"},
]


def test_person_word():
    q, aug = _alias_augment(_Store(ROWS), "我爱人叫什么")
    assert aug == ["配偶"], aug
    assert q == "我爱人叫什么 配偶"


def test_no_self_no_aug():
    q, aug = _alias_augment(_Store(ROWS), "爱人是啥")
    assert aug == [] and q == "爱人是啥"


def test_long_word_first_and_cap():
    # 单字「斤」太泛，故意不触发；「体重多少斤」含规范词也不再补
    q, aug = _alias_augment(_Store(ROWS), "我最近称出来多少斤")
    assert aug == [], aug
    # 两个口语词都映射到「配偶」→ 去重成一个
    q2, aug2 = _alias_augment(_Store(ROWS), "我媳妇和我爱人都叫什么")
    assert aug2 == ["配偶"], aug2


def test_canonical_already_present_skipped():
    q, aug = _alias_augment(_Store(ROWS), "我配偶是谁")
    assert aug == [], aug


def test_db_error_is_silent():
    q, aug = _alias_augment(_Store(ROWS, boom=True), "我爱人叫什么")
    assert aug == [] and q == "我爱人叫什么"


def test_empty_query():
    q, aug = _alias_augment(_Store(ROWS), "")
    assert q == "" and aug == []


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print("  ok", name)
    print("全绿")
