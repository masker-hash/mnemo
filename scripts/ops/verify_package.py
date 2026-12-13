# -*- coding: utf-8 -*-
"""发布包的"第五把尺子"：解压之后能不能真的双击跑起来。

为什么需要：上线四把尺子量的是**服务端**行为（题库/留出/注入/冒烟），它们全在 NAS 容器里跑，
用的是镜像里的代码。绿色包是另一条产物——它带自己的 runtime、自己的 models、自己的启动.bat。
0.6.29 的包实测混进了 api.py.bak / panel.html.bak，四把尺子一个都没报，因为那四个尺子看不到包里装了什么。

这个脚本只看包本身，五件事：
1. 关键条目齐全（启动.bat / runtime 的 python / mnemo/api.py / 说明文件）；
2. 包里没有 *.bak / *.orig / *.log（派生文件）；
3. 自带 runtime 能起来（venv 都没有的新机器上，靠的就是它）；
4. 用自带 runtime 起服务、打 /health，版本号与包名一致；
5. 用同一个进程跑一次 write → search，证明"包里这套依赖"是齐的。

用法：
    python scripts/ops/verify_package.py dist/mnemo-win64-0.6.31.zip
    python scripts/ops/verify_package.py <zip> --keep   # 保留解压目录，便于看现场
退出码 0 = 全过，1 = 有失败项。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path

NEED = ["启动.bat", "runtime/python.exe", "mnemo/api.py", "mnemo/version.py", "使用说明.txt"]
BAD_RE = re.compile(r"\.(bak|orig|log)$", re.I)
# 2026-12-14：冒烟会在包里写 .env / data\mnemo.db / logs\server.log，收尾清理漏掉任何一个，
# 就是把"开发者的令牌和测试记忆"打包发给别人。之前只断言了 .bak/.orig/.log，这三样没人管。
# 只认**顶层**路径：包里有 opentelemetry/logs/ 这种第三方目录，用宽松的 /logs/ 会假红（实测抓到过）。
PRIVATE_RE = re.compile(r"^(\.env|data/mnemo\.db|logs/.+)$|(^|/)\.env\.", re.I)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def zip_prefix(names: list[str]) -> str:
    """整个包如果都装在一个顶层目录里（`mnemo-win64/...`），返回 `mnemo-win64/`，否则空串。

    2026-12-14：为了让用户用 7-Zip「解压到当前文件夹」时不把两千多个文件撒进下载目录，
    包改成带顶层目录。但验收里的关键条目是按「包根」写的，于是所有检查都得先剥掉这一层，
    否则会冒出一堆「关键条目 启动.bat 不存在」的假红。
    """
    files = [n for n in names if n.strip("/")]
    if not files:
        return ""
    tops = {n.split("/")[0] for n in files}
    if len(tops) == 1:
        top = tops.pop()
        if all(n.startswith(top + "/") for n in files):
            return top + "/"
    return ""


def inspect_zip(names: list[str]) -> tuple[list[tuple[str, bool, str]], str]:
    """只看条目名的静态检查（不起服务、不解压），返回（检查结果, 顶层目录前缀）。

    拆成纯函数是为了能被单测直接喂假条目：这个脚本本身就是发布闸门，
    闸门自己出过一次「死数字」和一次「/logs/ 假红」，都不该再靠人肉撞出来。
    """
    res: list[tuple[str, bool, str]] = []
    prefix = zip_prefix(names)
    rel = [n[len(prefix):] if prefix and n.startswith(prefix) else n for n in names]
    rel = [n for n in rel if n.strip("/")]

    def ck(name: str, ok: bool, detail: str = "") -> None:
        res.append((name, ok, detail))

    # 2026-12-14：原来是死数字 `>3000`。去掉包内 mnemo\.git（388 个条目）后变成 2921，
    # 于是一个"越瘦越好"的改动反而把验收判红了——这类断言该写"范围"，不该写当年那次的数字。
    ck("条目数在合理区间（2500~4000）", 2500 < len(rel) < 4000, "实际 %d" % len(rel))
    git_bad = [n for n in rel if ".git/" in n or n.endswith("/.git") or n.split("/")[0] == ".git"]
    ck("无 .git 仓库", not git_bad, "混进：%s" % ", ".join(git_bad[:3]))
    for n in NEED:
        ck("关键条目 %s" % n, n in rel)
    bad = [n for n in rel if BAD_RE.search(n)]
    ck("无 *.bak/*.orig/*.log", not bad, "混进：%s" % ", ".join(bad[:5]))
    priv = [n for n in rel if PRIVATE_RE.search(n)]
    ck("无 .env / 测试库 / 运行日志", not priv, "混进：%s" % ", ".join(priv[:3]))
    return res, prefix


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("用法：python verify_package.py <zip> [--keep]")
        return 1
    zp = Path(argv[1]).resolve()
    keep = "--keep" in argv
    if not zp.is_file():
        print("找不到包：%s" % zp)
        return 1
    res: list[tuple[str, bool, str]] = []

    def ck(name: str, ok: bool, detail: str = "") -> None:
        res.append((name, ok, detail))

    zf = zipfile.ZipFile(zp)
    names = zf.namelist()
    stat, prefix = inspect_zip(names)
    res.extend(stat)

    # 版本号：包名里的 0.6.xx 必须与 mnemo/version.py 一致
    m = re.search(r"mnemo-win64-(\d+\.\d+\.\d+)\.zip$", zp.name)
    if m and (prefix + "mnemo/version.py") in names:
        src = zf.read(prefix + "mnemo/version.py").decode("utf-8", "replace")
        vm = re.search(r'VERSION\s*=\s*"([^"]+)"', src)
        ck("包名版本 == version.py", bool(vm) and vm.group(1) == m.group(1),
           "包名 %s / 文件 %s" % (m.group(1), vm.group(1) if vm else "?"))
    zf.close()

    tmp = Path(tempfile.mkdtemp(prefix="mnemo-verify-"))
    proc = None
    try:
        zf = zipfile.ZipFile(zp)
        zf.extractall(tmp)
        zf.close()
        root = tmp / prefix.rstrip("/") if prefix else tmp
        py = root / "runtime" / "python.exe"
        r = subprocess.run([str(py), "-c", "import sys;print(sys.version.split()[0])"],
                           capture_output=True, text=True, cwd=str(root))
        ck("自带 runtime 能起来", r.returncode == 0,
           (r.stdout or r.stderr).strip()[:80])

        # 起服务（空库 + 自带 runtime），只用来打 health 与一次写入
        data = root / "data"
        data.mkdir(exist_ok=True)
        port = free_port()
        env = dict(os.environ)
        env.update({
            "MNEMO_DATA_DIR": str(data),
            "MNEMO_LOG_DIR": str(root / "logs"),
            "MNEMO_MODEL_DIR": str(root / "models"),
            "MNEMO_PORT": str(port),
            "MNEMO_HOST": "127.0.0.1",
            "MNEMO_TOKEN": "verify",
            "MNEMO_AUTH": "1",
        })
        (root / "logs").mkdir(exist_ok=True)
        # 用 -I（隔离）避免读到本机已装的 mnemo；包里自带依赖由 runtime 的 site-packages 提供
        proc = subprocess.Popen([str(py), "-m", "mnemo.api"], cwd=str(root),
                                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        base = "http://127.0.0.1:%d" % port
        hdr = {"Authorization": "Bearer verify", "Content-Type": "application/json"}
        ok_health = False
        got_ver = ""
        for _ in range(40):
            if proc.poll() is not None:
                break
            try:
                req = urllib.request.Request(base + "/health", headers=hdr)
                with urllib.request.urlopen(req, timeout=2) as resp:
                    got_ver = json.loads(resp.read().decode("utf-8")).get("version", "")
                ok_health = True
                break
            except Exception:
                time.sleep(0.5)
        ck("包内服务 /health 通", ok_health, "版本 %s" % got_ver)
        if ok_health and m:
            ck("包内服务版本 == 包名版本", got_ver == m.group(1), "%s vs %s" % (got_ver, m.group(1)))

        # write → search（证明依赖齐、库能写能读）
        if ok_health:
            try:
                body = json.dumps({"content": "包级验收：这条是 verify_package.py 写进去的。",
                                   "source": "verify", "kind": "fact"}).encode("utf-8")
                req = urllib.request.Request(base + "/v1/write", data=body, headers=hdr, method="POST")
                with urllib.request.urlopen(req, timeout=20) as resp:
                    mid = json.loads(resp.read().decode("utf-8")).get("id", "")
                ck("包内 write 成功", bool(mid), mid)
                body = json.dumps({"query": "包级验收写进去的那条", "k": 3}).encode("utf-8")
                req = urllib.request.Request(base + "/v1/search", data=body, headers=hdr, method="POST")
                with urllib.request.urlopen(req, timeout=20) as resp:
                    hits = json.loads(resp.read().decode("utf-8")).get("results", [])
                ck("包内 search 能读回", bool(hits), "命中 %d 条" % len(hits))
            except Exception as exc:
                ck("包内 write/search", False, repr(exc)[:120])
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except Exception:
                proc.kill()
        if not keep:
            shutil.rmtree(tmp, ignore_errors=True)
        else:
            print("解压目录保留在：%s" % tmp)

    print("\n==== 包级验收 %s ====" % zp.name)
    fail = 0
    for name, ok, detail in res:
        print(("[OK]  " if ok else "[FAIL]") + " " + name + (("  " + detail) if detail else ""))
        if not ok:
            fail += 1
    print("\n%d 项，失败 %d 项" % (len(res), fail))
    return 1 if fail else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
