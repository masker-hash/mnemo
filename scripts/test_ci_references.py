"""盯住 .github/workflows/ci.yml：它引用的脚本必须真在仓库里，两条硬规矩也不能被改回去。

五条断言，每条都对应一种"CI 看着绿、其实没咬人"的具体失效：

1. ci.yml 里出现的每个 `scripts/xxx` 路径都得在仓库里存在。旧版本就吃过这个亏：
   workflow 里写着一个早就被改名的脚本，GitHub 上那一步红在"文件不存在"，
   本地谁也没发现（因为本地从来不跑 workflow）。改路径/改名/删脚本时这条会先红。
2. `smoke`（ubuntu）档必须有一步跑 `scripts/run_tests.ps1`。
   2026-12-14 之前两档都只做 compileall + 起服务冒烟，一个单测都不跑，
   "CI 绿" ≠ "单测过"。这条防的就是有人把这步删掉。
3. `windows` 档同样必须有跑单测的那一步。
4. `windows` 档"起服务 + 冒烟 + 导出断言"必须在**同一个 step**里。
   分成两个 step 会红：step 收尾时子进程被回收，第二个 step 连不上（实测 ConnectionRefused）。
5. `windows` 档不许用 `Invoke-WebRequest` 读 body：它把 body 当 byte[]，
   1 条记忆会被数成 1280 行（实测），导出断言直接假红。用 `curl.exe`。

注：pyyaml 只在开发机/CI 的依赖里，装不上时这组断言直接 skip，不让它把单测拖红。
"""
from __future__ import annotations

import pathlib
import re
import unittest

REPO = pathlib.Path(__file__).resolve().parents[1]
CI = REPO / ".github" / "workflows" / "ci.yml"

try:
    import yaml  # type: ignore
except Exception:  # pragma: no cover - 没装 pyyaml 就跳过
    yaml = None

# 只认 scripts/ 下的相对路径；行尾的标点去掉（CI 里常写成 `scripts\run_tests.ps1 -Quiet`）
SCRIPT_REF = re.compile(r"scripts[\\/][A-Za-z0-9_.\\/-]+\.(?:py|ps1|cmd|bat)")


def load_ci():
    if yaml is None:
        raise unittest.SkipTest("没装 pyyaml，跳过 ci.yml 断言")
    with CI.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def steps_of(workflow, job):
    return (workflow.get("jobs", {}).get(job, {}) or {}).get("steps", []) or []


def strip_comments(text: str) -> str:
    """去掉 `#` 开头的整行——CI 里那句「用 curl.exe 而不是 Invoke-WebRequest」
    是写给后人的注释，不能算成「这一步在用 Invoke-WebRequest」。"""
    return "\n".join(ln for ln in text.splitlines() if not ln.strip().startswith("#"))


def step_text(step) -> str:
    """把一步里所有可能藏命令的字段拼起来。"""
    parts = []
    for key in ("run", "uses", "name"):
        v = step.get(key)
        if isinstance(v, str):
            parts.append(v)
    with_ = step.get("with")
    if isinstance(with_, dict):
        parts.extend(str(x) for x in with_.values())
    return strip_comments("\n".join(parts))


class CiReferencesTest(unittest.TestCase):
    def setUp(self):
        self.ci = load_ci()

    def test_script_paths_exist(self):
        text = CI.read_text(encoding="utf-8")
        refs = sorted(set(SCRIPT_REF.findall(text)))
        self.assertTrue(refs, "ci.yml 里一个 scripts/ 路径都没找到，正则或文件本身出问题了")
        missing = []
        for ref in refs:
            rel = ref.replace("\\", "/")
            if not (REPO / rel).exists():
                missing.append(rel)
        self.assertEqual(missing, [], f"ci.yml 引用了仓库里不存在的脚本：{missing}")

    def test_ubuntu_runs_unit_tests(self):
        runs = [step_text(s) for s in steps_of(self.ci, "smoke")]
        hit = [t for t in runs if "run_tests.ps1" in t]
        self.assertTrue(hit, "smoke（ubuntu）档没有跑单测的那一步")
        self.assertTrue(any("pwsh" in t for t in hit), "ubuntu 档跑 run_tests.ps1 必须用 pwsh")

    def test_windows_runs_unit_tests(self):
        runs = [step_text(s) for s in steps_of(self.ci, "windows")]
        self.assertTrue(
            any("run_tests.ps1" in t for t in runs),
            "windows 档没有跑单测的那一步",
        )

    def test_windows_smoke_single_step(self):
        runs = [step_text(s) for s in steps_of(self.ci, "windows")]
        combos = [t for t in runs if "run_local.py" in t and "smoke_test.py" in t]
        self.assertEqual(
            len(combos), 1,
            "windows 档的「起服务 + 冒烟」必须正好在同一个 step 里（拆开会 ConnectionRefused）",
        )

    def test_windows_no_invoke_webrequest(self):
        runs = [step_text(s) for s in steps_of(self.ci, "windows")]
        bad = [t for t in runs if "Invoke-WebRequest" in t]
        self.assertEqual(bad, [], "windows 档别用 Invoke-WebRequest，body 会变成 byte[]，用 curl.exe")


if __name__ == "__main__":
    unittest.main(verbosity=2)
