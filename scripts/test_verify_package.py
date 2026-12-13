"""给发布闸门自己上单测：scripts/ops/verify_package.py 的静态检查部分。

为什么值得单独测：这个脚本是"包能不能发"的唯一闸门，可它自己出过两次假红——
一次是把条目数写成死数字 `>3000`（越瘦身越判红），一次是把 `/logs/` 写成宽松正则
（命中第三方 opentelemetry/logs 目录）。两次都是靠人肉撞出来的，不该再来第三次。
所以把「只看条目名」的部分抽成纯函数 inspect_zip()，这里直接喂假条目集合。

七条断言：
1. 正常包（含全部关键条目）→ 静态检查全绿；
2. 条目数明显偏少（比如只打了个壳）→ 区间断言报红，说明它不是恒真；
3. 混进 `mnemo/api.py.bak` → 派生文件断言报红并指名；
4. 混进顶层 `.env` / `data/mnemo.db` / `logs/server.log` → 私密产物断言报红；
5. 包里有第三方 `opentelemetry/logs/trace`（不是 .log 文件、不在顶层 logs/）→ 不许假红；
6. 整个包套了一层顶层目录 `mnemo-win64/` → 关键条目仍全绿（证明改成带目录的包不会假红）；
7. 缺 `启动.bat` → 恰好那一条报红，其余关键条目不受影响。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts" / "ops"))

from verify_package import NEED, inspect_zip, zip_prefix  # noqa: E402


def filler(n: int) -> list[str]:
    """凑条目数用的占位条目（真实包里就有几千个第三方文件）。"""
    return ["runtime/Lib/site-packages/pkg%d/mod%d.py" % (i % 50, i) for i in range(n)]


def base_names(extra: int = 2700) -> list[str]:
    return list(NEED) + ["mnemo/version.py"] + filler(extra)


def verdicts(names: list[str]) -> dict[str, tuple[bool, str]]:
    res, _ = inspect_zip(names)
    return {n: (ok, d) for n, ok, d in res}


class InspectZipTest(unittest.TestCase):
    def test_clean_package_all_green(self):
        v = verdicts(base_names())
        self.assertTrue(all(ok for ok, _ in v.values()), {k: d for k, (ok, d) in v.items() if not ok})

    def test_entry_count_is_a_range_not_a_dead_number(self):
        v = verdicts(base_names(extra=10))
        self.assertFalse(v["条目数在合理区间（2500~4000）"][0], "条目数只有十几个却判绿，区间断言等于没有")

    def test_bak_file_is_caught_by_name(self):
        names = base_names() + ["mnemo/api.py.bak"]
        v = verdicts(names)
        self.assertFalse(v["无 *.bak/*.orig/*.log"][0])
        self.assertIn("api.py.bak", v["无 *.bak/*.orig/*.log"][1])

    def test_private_artifacts_are_caught(self):
        names = base_names() + [".env", "data/mnemo.db", "logs/server.log"]
        v = verdicts(names)
        self.assertFalse(v["无 .env / 测试库 / 运行日志"][0])
        self.assertIn(".env", v["无 .env / 测试库 / 运行日志"][1])

    def test_third_party_logs_dir_is_not_a_false_red(self):
        names = base_names() + ["runtime/Lib/site-packages/opentelemetry/logs/trace"]
        v = verdicts(names)
        self.assertTrue(v["无 .env / 测试库 / 运行日志"][0], "第三方目录里的 logs 被当成运行日志，假红")
        self.assertTrue(v["无 *.bak/*.orig/*.log"][0])

    def test_top_level_wrapper_dir_still_passes(self):
        names = ["mnemo-win64/" + n for n in base_names()]
        self.assertEqual(zip_prefix(names), "mnemo-win64/")
        v = verdicts(names)
        missing = [k for k, (ok, _) in v.items() if not ok]
        self.assertEqual(missing, [], "带顶层目录的包，关键条目检查假红：%s" % missing)

    def test_missing_launcher_flags_exactly_one_item(self):
        names = [n for n in base_names() if n != "启动.bat"]
        v = verdicts(names)
        bad = [k for k, (ok, _) in v.items() if not ok]
        self.assertEqual(bad, ["关键条目 启动.bat"], "缺启动.bat 应该只红这一条，实际红了：%s" % bad)


if __name__ == "__main__":
    unittest.main(verbosity=2)
