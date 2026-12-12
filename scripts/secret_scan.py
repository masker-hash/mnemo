# -*- coding: utf-8 -*-
"""仓内凭据扫描（T1，2026-12-11）。

为什么要有它：
  2026-12-11 发现 `masker-hash/mnemo` 的 git 历史里有明文凭据
  （`1ccddcd` 的 mnemo/redact.py、mnemo/scheduler.py；`96f3564` diff 里还有
  家庭号码 / LAN IP / 通知 URL / 人格名）。仓库已整体删除，但**根因没堵**：
  写代码时把口令直接写进常量，提交时没人拦。

它和 mnemo/secret_audit.py 的分工：
  - secret_audit.py 扫的是**库里的记忆内容**（运行时），复用写入侧脱敏器。
  - 本脚本扫的是**仓里的源码与文档**（提交前），管的是"别把口令写进代码"。
  两者不重叠，也别合并。

设计：
  1. 只报位置和规则名，**绝不回显原值**（连前 4 位都不给）。终端会被截图。
  2. error 级：确定是凭据（固定前缀、私钥块、URL 内嵌口令、标签+值）。
     warn 级：内网地址+端口这类"不算凭据但会泄露拓扑"的东西。
  3. 找不到就退出 0；有 error 退出 1。加 --warn-only 则永远退出 0。
  4. 二进制、模型、.git、虚拟环境一律跳过，不做白名单式豁免。

用法：
    python scripts/secret_scan.py                # 扫全仓
    python scripts/secret_scan.py --warn-only    # 只报告不拦
    python scripts/secret_scan.py --staged       # 只扫 git 暂存区的文件
    python scripts/secret_scan.py --json
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys

# ---------------------------------------------------------------- 规则

RULES: list[tuple[str, str, re.Pattern]] = [
    # 私钥块整段
    ("pem", "error", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    # 有固定形态的令牌前缀
    ("token-prefix", "error", re.compile(
        r"(?i)(?:sk-[A-Za-z0-9]{16,}"
        r"|gh[pousr]_[A-Za-z0-9]{20,}"
        r"|github_pat_[A-Za-z0-9_]{20,}"
        r"|xox[abprs]-[A-Za-z0-9-]{10,}"
        r"|AKIA[0-9A-Z]{16}"
        r"|hf_[A-Za-z0-9]{20,}"
        r"|glpat-[A-Za-z0-9_-]{16,}"
        r"|mgw-[A-Za-z0-9]{16,}"
        r"|cfut_[A-Za-z0-9]{16,}"
        r"|psn_ro_[A-Za-z0-9._-]{8,}"
        r"|desk_[0-9a-f]{16,})"
    )),
    # 赋值形态：password = "xxx" / DB_PASSWORD = "xxx"
    ("assign-secret", "error", re.compile(
        r"(?i)(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|"
        r"private[_-]?key|auth[_-]?token|maint[_-]?token)\s*[:=]\s*"
        r"[\"'](?P<v>[^\"'\s]{6,})[\"']"
    )),
    # 中文标签 + 紧邻值：口令是 zg761103
    ("zh-label", "error", re.compile(
        r"(?:密码|口令|令牌|密钥|私钥)\s*(?:是|为|[:：=])\s*"
        r"(?P<v>[A-Za-z0-9!@#$%^&*._~+/?-]{5,})"
    )),
    # URL 内嵌口令
    ("url-cred", "error", re.compile(
        r"(?i)[a-z][a-z0-9+.-]*://[^:/@\s]+:(?P<v>[^@\s]{4,})@"
    )),
    # 命令行传口令
    ("cmd-pw", "error", re.compile(
        r"(?i)(?:sshpass\s+-p\s+|\s-pw\s+|--password[=\s]+|-password[=\s]+)"
        r"[\"']?(?P<v>[A-Za-z0-9!@#$%^&*._~+/?-]{4,})"
    )),
    # 内网地址 + 端口（泄露拓扑，不算凭据）。127.0.0.1 是本机循环地址，不算。
    ("lan-endpoint", "warn", re.compile(
        r"\b(?:10|192\.168|172\.(?:1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}"
        r"(?::\d{2,5})?\b"
    )),
    # 中国手机号
    ("cn-mobile", "warn", re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")),
]

# 这些值看起来像占位符，不算
_PLACEHOLDER = re.compile(
    r"(?i)^(?:\*{3,}|x{2,}|\.{3,}|<[^>]*>|\{[^}]*\}|\$\{[^}]*\}|\$[A-Z_]+|"
    r"os\.environ.*|getenv.*|none|null|changeme|placeholder|your[_-].*|"
    r"todo|tbd|example.*|dummy.*|test.*|password|passwd|pwd|secret|token|"
    r"key|apikey|user|username|oauth|bearer)$"
)

# 需要显式豁免的路径（glob）。默认空：宁可误报，也不静默放过。
IGNORE_FILE = ".secretscan-ignore"


def _norm_val(v: str) -> str:
    """去掉值两端的引号/反引号/标点，避免把 `xxx` 当成真值。"""
    return v.strip().strip("\"'`，。；、（）()[]{}<>:：,.;")


def _load_ignore(root: str) -> list[str]:
    path = os.path.join(root, IGNORE_FILE)
    pats: list[str] = []
    if not os.path.isfile(path):
        return pats
    with open(path, "r", encoding="utf-8", errors="ignore") as fh:
        for line in fh:
            line = line.split("#", 1)[0].strip()
            if line:
                pats.append(line.replace("\\", "/"))
    return pats


def _ignored(rel: str, pats: list[str]) -> bool:
    import fnmatch
    return any(fnmatch.fnmatch(rel, p) for p in pats)

SKIP_DIRS = {
    ".git", ".hg", ".svn", "__pycache__", ".venv", "venv", "node_modules",
    "models", "_dist", "dist", "build", ".mypy_cache", ".pytest_cache",
}
SKIP_EXT = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".pdf", ".zip", ".gz",
    ".7z", ".rar", ".onnx", ".bin", ".safetensors", ".pt", ".pth", ".db",
    ".sqlite", ".sqlite3", ".woff", ".woff2", ".ttf", ".mp4", ".mp3", ".pyc",
}
MAX_BYTES = 2 * 1024 * 1024


def _is_placeholder(v: str) -> bool:
    v = _norm_val(v)
    if not v:
        return True
    if _PLACEHOLDER.match(v):
        return True
    # 纯数字短串多半是端口/版本号
    if v.isdigit() and len(v) <= 5:
        return True
    # 全同字符（aaaaaa）
    if len(set(v)) == 1:
        return True
    return False


def _iter_files(root: str):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            ext = os.path.splitext(name)[1].lower()
            if ext in SKIP_EXT:
                continue
            path = os.path.join(dirpath, name)
            try:
                if os.path.getsize(path) > MAX_BYTES:
                    continue
            except OSError:
                continue
            yield path


def _staged_files(root: str) -> list[str]:
    try:
        out = subprocess.run(
            ["git", "-C", root, "diff", "--cached", "--name-only", "--diff-filter=ACM"],
            capture_output=True, text=True, check=True,
        ).stdout
    except Exception:
        return []
    files = []
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        p = os.path.join(root, line.replace("/", os.sep))
        if os.path.isfile(p) and os.path.splitext(p)[1].lower() not in SKIP_EXT:
            files.append(p)
    return files


def scan_file(path: str, root: str) -> list[dict]:
    hits: list[dict] = []
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            for lineno, line in enumerate(fh, 1):
                if len(line) > 4000:          # 压缩后的单行 JS，跳过
                    continue
                for name, level, rx in RULES:
                    for m in rx.finditer(line):
                        try:
                            val = m.group("v")
                        except IndexError:
                            val = ""
                        if val and _is_placeholder(val):
                            continue
                        hits.append({
                            "file": os.path.relpath(path, root).replace(os.sep, "/"),
                            "line": lineno,
                            "rule": name,
                            "level": level,
                            "excerpt": _mask_line(line),
                        })
                        break                     # 一行一条，别刷屏
    except OSError:
        return []
    return hits


def _mask_line(line: str) -> str:
    """把行内的可疑片段换成 ***，只留上下文。"""
    s = line.strip()
    s = re.sub(r"(?i)((?:password|passwd|pwd|secret|token|api[_-]?key|口令|密码)\s*[:=是为]?\s*)[^\s,;\"']{4,}",
               r"\1***", s)
    s = re.sub(r"[A-Za-z0-9!@#$%^&*._~+/?-]{12,}", "***", s)
    return s[:120]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    ap.add_argument("--staged", action="store_true")
    ap.add_argument("--warn-only", action="store_true")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()

    root = os.path.abspath(a.root)
    files = _staged_files(root) if a.staged else list(_iter_files(root))

    hits: list[dict] = []
    ignore = _load_ignore(root)
    for p in files:
        # 扫描器自己会被自己的规则命中（规则里就写着这些词），跳过
        if os.path.basename(p) == "secret_scan.py":
            continue
        rel = os.path.relpath(p, root).replace(os.sep, "/")
        if _ignored(rel, ignore):
            continue
        hits.extend(scan_file(p, root))

    errors = [h for h in hits if h["level"] == "error"]
    warns = [h for h in hits if h["level"] == "warn"]

    if a.json:
        print(json.dumps({"ok": not errors, "scanned": len(files),
                          "error": len(errors), "warn": len(warns),
                          "hits": hits}, ensure_ascii=False, indent=1))
    else:
        print("扫描 %d 个文件，error %d，warn %d" % (len(files), len(errors), len(warns)))
        for h in errors + warns:
            print("  [%s] %s:%d  %s  | %s"
                  % (h["level"].upper(), h["file"], h["line"], h["rule"], h["excerpt"]))
        if not hits:
            print("  未发现疑似凭据")

    if a.warn_only:
        return 0
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())