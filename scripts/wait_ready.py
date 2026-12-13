"""等记忆库就绪：在**一个** python 进程里轮询 /health，直到通或超时。

为什么要有它：绿色包的 `启动.bat` 原来是「先 `timeout /t 1`，再用 `python -c urlopen`
探一次，循环 25 次」。service 自己 2.5 秒就起来了，但那个循环每轮都新起一个 python 进程
（冷启动 0.3 秒起步，首次还要被 Defender 扫），于是用户要等 8~10 秒才看到浏览器。
2026-12-14 实测：独立起服务 2.56 秒；走 bat 首次 8.9 秒、第二次 10.2 秒——多出来的全在启动器里。
这里一个进程轮询、间隔 0.2 秒，既少起进程也少等待。

用法（启动器里就这样调）：
    runtime\\python.exe scripts\\wait_ready.py --port 7788 --timeout 30
退出码：0 = /health 通且返回里带 schema；1 = 超时或端口上不是记忆库。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request


def probe(url: str, timeout: float) -> bool:
    """通且真的是记忆库：/health 的 JSON 里必须有 schema 键。"""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            body = r.read()
    except (urllib.error.URLError, OSError, ValueError):
        return False
    try:
        obj = json.loads(body)
    except ValueError:
        return False
    return isinstance(obj, dict) and "schema" in obj


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--timeout", type=float, default=30.0)
    ap.add_argument("--interval", type=float, default=0.2)
    ap.add_argument("--quiet", action="store_true")
    a = ap.parse_args(argv)

    url = "http://%s:%d/health" % (a.host, a.port)
    t0 = time.perf_counter()
    while True:
        if probe(url, timeout=1.0):
            if not a.quiet:
                print("ready %.2fs" % (time.perf_counter() - t0))
            return 0
        if time.perf_counter() - t0 > a.timeout:
            if not a.quiet:
                print("timeout %.2fs" % (time.perf_counter() - t0))
            return 1
        time.sleep(a.interval)


if __name__ == "__main__":
    sys.exit(main())
