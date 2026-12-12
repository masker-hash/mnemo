"""inject 的 owner 并池：加分、去重、排序、异常不炸。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mnemo.inject import _merge_owner  # noqa: E402


class _Store:
    def __init__(self, owner_hits, boom=False):
        self.owner_hits = owner_hits
        self.boom = boom

    def search(self, q, k=8, touch=False, scope=None, **kw):
        if self.boom:
            raise RuntimeError("search down")
        assert scope == "owner", scope
        return {"results": list(self.owner_hits)}


def test_owner_row_gets_boost_and_wins():
    res = {"results": [{"id": "a", "score": 0.20}]}
    n = _merge_owner(_Store([{"id": "o", "score": 0.19}]), "我现在用的手机是哪款",
                     res, 0.02)
    assert n == 1
    assert res["results"][0]["id"] == "o", res["results"]      # 0.21 > 0.20
    assert res["results"][0]["owner_boost"] == 0.02


def test_duplicate_id_not_doubled():
    res = {"results": [{"id": "a", "score": 0.30}]}
    n = _merge_owner(_Store([{"id": "a", "score": 0.29}]), "我手机", res, 0.02)
    assert n == 0
    assert [x["id"] for x in res["results"]] == ["a"]


def test_low_owner_row_stays_behind():
    res = {"results": [{"id": "a", "score": 0.30}]}
    _merge_owner(_Store([{"id": "o", "score": 0.10}]), "我手机", res, 0.02)
    assert [x["id"] for x in res["results"]] == ["a", "o"]


def test_search_error_is_silent():
    res = {"results": [{"id": "a", "score": 0.2}]}
    n = _merge_owner(_Store([], boom=True), "我手机", res, 0.02)
    assert n == 0 and len(res["results"]) == 1


def test_boost_zero_is_noop():
    res = {"results": [{"id": "a", "score": 0.2}]}
    n = _merge_owner(_Store([{"id": "o", "score": 0.19}]), "我手机", res, 0.0)
    assert n == 1
    assert res["results"][0]["id"] == "a"


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print("  ok", name)
    print("全绿")
