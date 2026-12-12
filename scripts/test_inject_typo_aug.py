"""inject 的错别字补词：只追加、正字已在就不补、最多两个、正常词不误伤。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mnemo.inject import _typo_augment  # noqa: E402


def test_backup_typo():
    q, aug = _typo_augment("备分策略是哪五条")
    assert aug == ["备份"], aug
    assert q == "备分策略是哪五条 备份"


def test_password_typo():
    q, aug = _typo_augment("密马管理器怎么配")
    assert aug == ["密码"], aug


def test_canonical_present_skipped():
    # 正字已在问句里，错字再出现也不补（避免把已经写对的问句撑长）
    q, aug = _typo_augment("备份和备分是一回事吗")
    assert aug == [] and q == "备份和备分是一回事吗"


def test_two_typos_capped():
    q, aug = _typo_augment("系通备分都出问题了")
    assert aug == ["备份", "系统"] or aug == ["系统", "备份"]
    assert len(aug) == 2


def test_normal_query_untouched():
    # 「欧亚」是正常词，不在错字表里；普通问句一个字都不加
    q, aug = _typo_augment("墙布品牌欧亚有哪些型号")
    assert aug == [] and q == "墙布品牌欧亚有哪些型号"


def test_no_typo_no_aug():
    q, aug = _typo_augment("NAS 备份路径映射表")
    assert aug == [] and q == "NAS 备份路径映射表"


def test_empty_query():
    q, aug = _typo_augment("")
    assert q == "" and aug == []


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print("  ok", name)
    print("全绿")
