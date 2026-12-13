"""盯住绿色包的两个 .bat 模板，防止"改的时候一脚踩回坑里"。

为什么要有这个测试：`启动.bat` / `停止.bat` 是 cmd 脚本，仓库里的单测碰不到它们，
只能在真机上双击验。历史上踩过的坑（都在这里加断言）：

1. 括号块里 `echo (文字)` —— 半角右括号会提前关掉整个 `( )` 块，
   诊断报告只落半截，头部全跑到屏幕上（2026-12-14 实测）。
2. 端口判据只匹配 `:7788 ` —— 本机连出去、对端 7788 的 TIME_WAIT 行也会命中，
   于是误判"本地被占"，白白换端口（2026-12-14 实测）。
3. 服务输出没有落盘 —— 起不来时诊断报告里"启动日志尾"永远是空的。
4. bat 是 GBK(936) 读的 —— 模板里不能出现 GBK 编不了的字符（比如某些表情、生僻字）。

判据故意写得"笨"：只断言必须存在的关键片段 + 一条真正能咬人的启发式
（echo 行带半角括号）。宁可粗糙，也要能在改坏时报红。
"""
from __future__ import annotations

import pathlib
import re
import unittest

REPO = pathlib.Path(__file__).resolve().parents[1]
PKG_SCRIPT = REPO / "打包绿色版.ps1"


def _here_string(text: str, var: str) -> str:
    """取出 PowerShell 里 `$var = @'` ... `'@` 的单引号 here-string 内容。"""
    start = re.search(r"\$%s\s*=\s*@'\r?\n" % re.escape(var), text)
    if not start:
        raise AssertionError(f"打包脚本里找不到 ${var} 的 here-string")
    end = text.find("\n'@", start.end())
    if end < 0:
        raise AssertionError(f"${var} 的 here-string 没有结束")
    return text[start.end():end]


class LauncherTemplateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not PKG_SCRIPT.exists():
            raise unittest.SkipTest("没有 打包绿色版.ps1（不在主仓里跑？）")
        cls.src = PKG_SCRIPT.read_text(encoding="utf-8")
        cls.start = _here_string(cls.src, "bat")
        cls.stop = _here_string(cls.src, "stop")

    # ---------- 坑 1：echo 行里不能有半角括号 ----------
    def test_echo_no_halfwidth_parens(self):
        bad = []
        for line in self.start.splitlines():
            s = line.strip()
            if not s.lower().startswith("echo"):
                continue
            # `echo.`、空行不算；真正要拦的是 "echo (文字)" 这种
            if "(" in s or ")" in s:
                bad.append(s)
        self.assertEqual(bad, [], "echo 行里出现半角括号，会提前闭合 cmd 的 ( ) 块：\n" + "\n".join(bad))

    # ---------- 坑 2：端口判据必须带 LISTENING ----------
    def test_port_probe_requires_listening(self):
        self.assertIn("LISTENING", self.start, "端口扫描丢了 LISTENING 判据，会被远端 TIME_WAIT 骗")
        # 出现端口扫描的地方必须紧跟一句 LISTENING 过滤
        self.assertRegex(
            self.start,
            r'findstr /C:":%%P "[\s\S]{0,200}?LISTENING',
            "端口扫描的 findstr 后面没有 LISTENING 过滤",
        )
    # ---------- 坑 3：服务输出要落盘 ----------
    def test_server_output_persisted(self):
        self.assertIn(r"logs\server.log", self.start, "服务输出没重定向到 logs\\server.log，起不来时无话可说")
        self.assertIn("诊断报告.txt", self.start)

    # ---------- 停止脚本的安全线 ----------
    def test_stop_is_conservative(self):
        self.assertIn("logs\\port.txt", self.stop, "停止脚本没有按 port.txt 找端口，可能停错东西")
        self.assertIn("IMAGENAME eq python.exe", self.stop, "停止脚本丢了 python.exe 安全线")
        self.assertIn("taskkill", self.stop)

    # ---------- 坑 4：必须能用 GBK 写出去 ----------
    def test_templates_encodable_as_gbk(self):
        for name, body in (("启动.bat", self.start), ("停止.bat", self.stop)):
            try:
                body.encode("gbk")
            except UnicodeEncodeError as e:
                # 报告具体是哪个字符，改的时候一眼能看见
                ch = body[e.start:e.start + 1]
                self.fail(f"{name} 里有 GBK 编不了的字符 {ch!r}（U+{ord(ch):04X}）")

    # ---------- 运行时的"已运行"识别不能只在 7788 ----------
    def test_already_running_checks_port_txt(self):
        self.assertIn("logs\\port.txt", self.start, "启动器只探 7788，换过端口后就会起重复实例")
        self.assertIn("RUNP", self.start)

    # ---------- 就绪等待：一个进程轮询，别每轮起 python ----------
    def test_wait_ready_uses_single_process(self):
        """2026-12-14 实测：服务 2.56 秒就绪，走启动器却要 8~10 秒。
        原因就是老循环每轮 `timeout /t 1` + 新起一个 python 探一次。
        现在必须调 scripts\\wait_ready.py（一个进程里 0.2 秒一拍）。"""
        self.assertIn("wait_ready.py", self.start, "就绪等待没走 wait_ready.py，又回到每轮起 python 的老写法")
        self.assertNotRegex(
            self.start,
            r"for /l .*?(1,1,\d+)[\s\S]{0,300}?urlopen",
            "启动器里还有'循环里每轮起 python 探健康'的老写法",
        )

    # ---------- 使用说明：别写死"几秒"，别漏"不用装 Python" ----------
    def test_readme_promise_and_prereq(self):
        """2026-12-14 实测：全新目录第一次双击到 /health 通是 8.9 秒，说明里却写"等 5 秒"。
        用户等 5 秒没弹出浏览器，就会以为坏了、去点第二次（等于起第二份）。
        所以：(1) 不许出现固定秒数的承诺；(2) 必须明确"不需要装 Python"。"""
        readme = _here_string(self.src, "readme")
        hit = re.search(r"等 ?\d+ ?秒", readme)
        self.assertIsNone(
            hit,
            "使用说明写了固定秒数（实测首次启动 8.9 秒，写死秒数会让人以为失败、去点第二次）：%s"
            % (hit.group(0) if hit else ""),
        )
        self.assertIn("不需要装 Python", readme, "说明里没告诉用户不用装 Python，容易被劝退")
        self.assertIn("诊断报告.txt", readme, "说明里没提诊断报告，出问题用户不知道拿什么")

    def test_readme_points_into_wrapper_dir(self):
        """2026-12-14：包改成带顶层 mnemo-win64\\ 目录，说明书得先说清楚"解压出文件夹、进去再双击"。
        不然用户会像以前一样在下载目录里找"启动.bat"，或者直接把 exe 拖出来单独放。"""
        readme = _here_string(self.src, "readme")
        self.assertIn("mnemo-win64", readme, "包有顶层目录了，使用说明却没提，用户会在解压目录里迷路")

    def test_readme_covers_upgrade_path(self):
        """2026-12-14：新版本解压出来是空目录，旧记忆在旧文件夹的 data 里。
        说明书不写这一步，用户升级后看到空库，就会以为数据丢了（或者去再建一个库）。
        三步缺一不可：先停止服务（跑着复制会拷出坏库）、复制 data、再启动。"""
        readme = _here_string(self.src, "readme")
        self.assertIn("data", readme, "使用说明没讲数据在哪个文件夹")
        self.assertRegex(readme, r"停止\.bat[\s\S]{0,400}data[\s\S]{0,400}复制",
                         "换新版本那一段没有按「先停止 → 复制 data → 再启动」的顺序写")


if __name__ == "__main__":
    unittest.main()
