#!/usr/bin/env python3
"""生成一个主令牌，并（可选）写进 .env。

用法：
    python scripts/gen_token.py                 # 只打印
    python scripts/gen_token.py --write         # 写进 .env（已存在则备份后替换）
"""
from __future__ import annotations

import argparse
import secrets
from pathlib import Path


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--write", action="store_true", help="写进当前目录的 .env")
    a = ap.parse_args()
    token = secrets.token_hex(16)
    if not a.write:
        print(token)
        return 0
    env = Path(".env")
    if env.exists():
        lines = env.read_text(encoding="utf-8").splitlines()
        env.with_suffix(".env.bak").write_text("\n".join(lines) + "\n", encoding="utf-8")
        lines = [ln for ln in lines if not ln.strip().startswith("MNEMO_TOKEN=")]
    else:
        lines = []
    lines.append(f"MNEMO_TOKEN={token}")
    env.write_text("\n".join(lines).strip() + "\n", encoding="utf-8")
    print(f"已写入 {env.resolve()} 的 MNEMO_TOKEN（旧文件备份为 .env.bak）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
