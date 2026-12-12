# -*- coding: utf-8 -*-
"""夜跑汇总行 + 趋势表的回归测试。

背景（2026-12-12）：抽取链跑了半个月，「一晚抽多少 / 判官砍多少 / 真进库几条」
一直靠手工统计。现在 nightly() 每跑完追加一行到 <data>/extract_nightly_stats.jsonl，
scripts/extract_stats.py 直接出表。这里守住三件事：
1. 一行一条，promote 明细被拍平（promoted/merged/dup_skipped）；
2. 目录不存在会自己建，写失败不抛（不许拖垮跑批）；
3. 读回来的累计与 add_rate 算得对，--days 过滤能筛。

跑法：python scripts/test_nightly_stats.py
"""
import importlib.util
import json
import sys
import tempfile
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mnemo import extract_v2 as m    # noqa: E402


def load_stats_mod():
    p = Path(__file__).resolve().parent / "extract_stats.py"
    spec = importlib.util.spec_from_file_location("extract_stats", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def fake_store(data_dir):
    st = types.SimpleNamespace(data_dir=data_dir)
    return types.SimpleNamespace(s=st, db=None)


def test_append_and_read():
    tmp = tempfile.mkdtemp(prefix="mnemo_stats_")
    store = fake_store(tmp)     # 目录存在
    t1 = {"sessions": 3, "cand": 40, "add": 12, "noop": 26, "dropped": 2, "saved": 12,
          "unjudged": 0, "truncated": 0, "took_ms": 1000, "took_all_ms": 2000,
          "promote": {"promoted": 8, "merged": 1, "skipped": 0, "dup_skipped": 3, "items": [1, 2]}}
    p = m._append_nightly_stats(store, t1)
    assert p and Path(p).exists(), "第一次没落盘"
    t2 = {"sessions": 2, "cand": 20, "add": 6, "noop": 13, "dropped": 1, "saved": 6,
          "took_ms": 500, "took_all_ms": 900}
    m._append_nightly_stats(store, t2)
    lines = [json.loads(x) for x in Path(p).read_text(encoding="utf-8").splitlines() if x.strip()]
    assert len(lines) == 2, "行数不对：%d" % len(lines)
    assert lines[0]["promote"]["promoted"] == 8
    assert lines[0]["promote"]["dup_skipped"] == 3
    assert "promote" not in lines[1], "没开 promote 不该写空对象"

    mod = load_stats_mod()
    rows = mod.load(p)
    agg = mod.summarize(rows)
    assert agg["runs"] == 2 and agg["cand"] == 60 and agg["add"] == 18
    assert agg["add_rate"] == 30.0, agg["add_rate"]
    assert agg["promoted"] == 8 and agg["dup_skipped"] == 3
    print("ok append/read/summarize")


def test_dir_missing_and_filter():
    tmp = tempfile.mkdtemp(prefix="mnemo_stats_")
    deep = str(Path(tmp) / "nested" / "data")      # 不存在的子目录
    p = m._append_nightly_stats(fake_store(deep), {"cand": 5, "add": 1})
    assert p and Path(p).exists(), "父目录没自动建"

    mod = load_stats_mod()
    old = {"at": "2020-01-01T00:00:00", "cand": 9, "add": 3}
    new = {"at": "2099-01-01T00:00:00", "cand": 5, "add": 1}
    path = str(Path(tmp) / "mix.jsonl")
    Path(path).write_text(json.dumps(old) + "\n" + json.dumps(new) + "\n", encoding="utf-8")
    assert len(mod.load(path)) == 2
    only_new = mod.load(path, days=7)
    assert len(only_new) == 1 and only_new[0]["cand"] == 5, only_new

    # 写失败不抛：data_dir 为空 → 返回空串
    assert m._append_nightly_stats(types.SimpleNamespace(s=None, db=None), {"cand": 1}) == ""
    print("ok dir/filter/failsoft")


if __name__ == "__main__":
    test_append_and_read()
    test_dir_missing_and_filter()
    print("全部通过")
