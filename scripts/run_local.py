#!/usr/bin/env python3
"""不用 Docker 也能起服务：给 PC / 笔记本 / 树莓派这类"有 Python 就行"的机器用。

做的事只有三件：
  1) 读同目录的 .env（没有就用环境变量），把 data/models/logs 三个目录默认指到当前目录；
  2) 建目录、打印令牌提示；
  3) 起 uvicorn（等价于 `python -m mnemo.cli serve`）。

用法（在仓库根目录）：
    python -m venv .venv
    .venv\\Scripts\\pip install -r requirements.txt      # Windows
    .venv/bin/pip install -r requirements.txt            # macOS / Linux
    python scripts/run_local.py                          # 默认 0.0.0.0:7788

常用参数：
    --port 7788  --host 127.0.0.1  --data ./data  --models ./models
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def fix_console_encoding() -> None:
    """让含中文的 print 在英文 Windows（cp1252）上不炸。2026-12-11 CI 实测：

        UnicodeEncodeError: 'charmap' codec can't encode characters in position 8-9
        File "scripts/run_local.py", line 67, in main
          print(f"[mnemo] 地址   = http://{host}:{port}")

    中文 Windows 代码页 936 装得下中文，所以本地从没复现；英文系统的用户一跑就崩，
    而且看起来像"服务起不来"。errors="replace"：一行日志编码不了就打成 ?，
    绝不因为一行字拖垮启动。

    注：不抽到公共模块——绿色包用的是 embeddable Python，_pth 隔离模式下
    sys.path 不含脚本目录，`import 同目录模块` 会 ModuleNotFoundError。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except (AttributeError, ValueError):
            pass  # 3.6 及以下，或被重定向成非 TextIOWrapper


def load_env_file(path: Path) -> None:
    """极简 .env 读取：KEY=VALUE，# 注释，值两边引号可去。不覆盖已有环境变量。"""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        k, v = k.strip(), v.strip().strip("'\"")
        if k and k not in os.environ:
            os.environ[k] = v


def main() -> int:
    fix_console_encoding()
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default=None)
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--data", default=None, help="数据目录（默认 ./data）")
    ap.add_argument("--models", default=None, help="模型目录（默认 ./models）")
    ap.add_argument("--logs", default=None, help="日志目录（默认 ./logs）")
    # 2026-12-13（0.6.43）：给绿色包/双击党用。启动脚本原来靠 `timeout /t 7` 盲等再开浏览器，
    # 首次运行要建库 + 加载模型，慢一点的机器 7 秒根本不够，页面会打不开——外行看到的是
    # "双击没反应"。改成服务自己探活（最多等 60 秒），就绪后再开，带令牌，一次点到位。
    ap.add_argument("--open", dest="open_browser", action="store_true",
                    help="服务就绪后自动打开带令牌的首页")
    a = ap.parse_args()

    load_env_file(ROOT / ".env")
    data = Path(a.data or os.environ.get("MNEMO_DATA_DIR") or ROOT / "data").resolve()
    models = Path(a.models or os.environ.get("MNEMO_MODEL_DIR") or ROOT / "models").resolve()
    logs = Path(a.logs or os.environ.get("MNEMO_LOG_DIR") or ROOT / "logs").resolve()
    for p in (data, models, logs):
        p.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("MNEMO_DATA_DIR", str(data))
    os.environ.setdefault("MNEMO_MODEL_DIR", str(models))
    os.environ.setdefault("MNEMO_LOG_DIR", str(logs))

    host = a.host or os.environ.get("MNEMO_HOST", "0.0.0.0")
    port = a.port or int(os.environ.get("MNEMO_PORT", "7788"))

    token = os.environ.get("MNEMO_TOKEN", "")
    print(f"[mnemo] data   = {data}")
    print(f"[mnemo] models = {models}")
    print(f"[mnemo] 地址   = http://{host}:{port}")
    if not token:
        print("[mnemo] 没设 MNEMO_TOKEN：只允许本机 127.0.0.1 访问（安全，但局域网里打不开）")
        print("[mnemo] 生成一个：python scripts/gen_token.py --write")
    else:
        # 2026-12-12（发布审计）：原来只印裸地址，首页和面板都要令牌，
        # 不懂电脑的人拿到地址也进不去。这里直接把能点的链接印出来。
        # host=0.0.0.0 印不出可点的地址，退到 127.0.0.1；别的设备访问请把 127.0.0.1 换成本机 IP。
        shown = "127.0.0.1" if host in ("0.0.0.0", "::") else host
        q = f"?token={token}"
        print(f"[mnemo] 首页（3D 星图） = http://{shown}:{port}/{q}")
        print(f"[mnemo] 管理面板        = http://{shown}:{port}/panel{q}")
        print(f"[mnemo] 文字总览        = http://{shown}:{port}/start{q}")
        print(f"[mnemo] 健康检查        = http://{shown}:{port}/health")
    if not any((models / n).exists() for n in ("model_quantized.onnx", "model.onnx")):
        print("[mnemo] 模型目录里没有 onnx 权重：会退到 hash 兜底（能跑，检索质量差）")
        print("[mnemo] 下载：python scripts/fetch_model.py --dest models")

    if a.open_browser:
        _open_when_ready(port, token, host)

    sys.path.insert(0, str(ROOT))
    from mnemo.cli import main as cli_main  # noqa: E402

    return cli_main(["serve", "--host", host, "--port", str(port)])


def _open_when_ready(port: int, token: str, host: str = "0.0.0.0") -> None:
    """后台探活，通了再打开浏览器（0.6.43）。

    探活用 127.0.0.1（服务可能监听 0.0.0.0，也可能只监听局域网 IP，探本机环回最稳）；
    打开用同样退到 127.0.0.1 的地址，并带上令牌——首页要令牌，不带就是 401。
    线程是 daemon：服务退出它不拖住进程。
    """
    import threading
    import time
    import urllib.request
    import webbrowser

    shown = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    url = f"http://{shown}:{port}/" + (f"?token={token}" if token else "")

    def _run() -> None:
        for _ in range(60):
            time.sleep(1)
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as r:
                    r.read(1)
                break
            except Exception:
                continue
        else:
            print("[mnemo] 等了 60 秒服务还没就绪，不自动开浏览器了；地址见上面的打印")
            return
        try:
            webbrowser.open(url)
        except Exception:
            print(f"[mnemo] 自动打开浏览器失败，手动点这个：{url}")

    threading.Thread(target=_run, daemon=True, name="mnemo-open").start()


if __name__ == "__main__":
    raise SystemExit(main())
