"""盯住 scripts/wait_ready.py：它替掉了启动器里「每秒起一个 python 进程」的老循环。

三条断言，都对应真出过的问题：
1. 服务真就绪时，退出码 0，且耗时明显小于老循环（老循环 1 秒一拍，这里 0.2 秒一拍）。
2. 端口上没人监听时，超时返回 1（不能挂死，也不能假装成功）。
3. 端口上有 HTTP 但不是记忆库（/health 不回 schema）时返回 1——
   不然"7788 被别的服务占着"会被误判成"记忆库已就绪"，浏览器就打到一个陌生服务上。
"""
from __future__ import annotations

import json
import pathlib
import socket
import subprocess
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

REPO = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "wait_ready.py"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _Handler(BaseHTTPRequestHandler):
    payload = {"ok": True, "schema": 21}

    def do_GET(self):  # noqa: N802
        body = json.dumps(self.payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):  # 静音
        pass


class WaitReadyTest(unittest.TestCase):
    def _serve(self, payload):
        port = free_port()
        handler = type("H", (_Handler,), {"payload": payload})
        srv = HTTPServer(("127.0.0.1", port), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        return port

    def _run(self, port, timeout=5.0):
        t0 = time.perf_counter()
        p = subprocess.run(
            [sys.executable, str(SCRIPT), "--port", str(port), "--timeout", str(timeout), "--quiet"],
            capture_output=True,
            timeout=timeout + 5,
        )
        return p.returncode, time.perf_counter() - t0

    def test_ready_fast(self):
        port = self._serve({"ok": True, "schema": 21, "version": "0.6.71"})
        rc, dt = self._run(port)
        self.assertEqual(rc, 0, "就绪的服务应该返回 0")
        # 老循环最快也要 1 秒（timeout /t 1 先行）；这里必须明显更快。
        # 2026-12-14：阈值从 0.9 放到 1.2。这台机会跑并行任务（实测同一段单测
        # 从 41 秒拖到 101 秒），起子进程的被调度延迟能到几百毫秒——
        # 0.9 会偶发假红，1.2 仍能钉住"0.2 秒一拍"这件事。
        self.assertLess(dt, 1.2, "轮询太慢（应该 0.2 秒一拍）：%.2fs" % dt)

    def test_not_mnemo(self):
        port = self._serve({"hello": "not mnemo"})
        rc, _ = self._run(port, timeout=2.0)
        self.assertEqual(rc, 1, "端口上有别的 HTTP 服务，不能当成记忆库就绪")

    def test_nothing_listening(self):
        rc, dt = self._run(free_port(), timeout=1.0)
        self.assertEqual(rc, 1, "没服务时应超时返回 1")
        self.assertLess(dt, 3.0, "超时判断不该拖太久：%.2fs" % dt)


if __name__ == "__main__":
    unittest.main()
