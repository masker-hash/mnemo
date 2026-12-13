# -*- coding: utf-8 -*-
"""文档里声明的「当前 schema 号」必须与 db.SCHEMA_VERSION 一致。

为什么要有这条（2026-12-14）：
README、CHANGELOG 头部、version.py 的注释里都用「（当前 N）」写明结构号。
N 原来写的是 20，代码早涨到 21 了没人改——同一个仓库里文档说 20、`/health` 说 21，
核对线上版本的人会先被文档骗一次。手写数字随代码漂移，靠记性防不住，只能让测试盯着。

口径（有意只认「（当前 N）」这一种写法）：
- CHANGELOG 里的历史条目会大量出现「schema 19」「19 → 20」这类叙述，它们是历史记录，
  本来就该小于当前值，不能当漂移报错；
- 所以只抓「schema … 当前 N」/「SCHEMA_VERSION … 当前 N」这种**声明当前值**的句式。

判据：
① 三个文档里至少有 1 处声明（一处都没有，说明这条线没人告诉读者了）；
② 每一处都必须等于 db.SCHEMA_VERSION。

跑法：python scripts/test_doc_schema_version.py
"""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from mnemo import db as dbmod  # noqa: E402

DOCS = ("README.md", "CHANGELOG.md", "mnemo/version.py")

# 「schema 号（当前 21）」「`db.SCHEMA_VERSION`（当前 21）」都算；
# 中间允许 0~30 个字（括号、"号"、反引号等），但不许跨行。
PAT = re.compile(r"[Ss][Cc][Hh][Ee][Mm][Aa](?:_?VERSION)?`?\s*号?[^\n]{0,30}?当前\s*(\d{1,3})")


def main() -> int:
    want = int(dbmod.SCHEMA_VERSION)
    found = []
    for rel in DOCS:
        p = ROOT / rel
        if not p.exists():
            print(f"[跳过] 文件不存在：{rel}")
            continue
        for lineno, line in enumerate(p.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
            for m in PAT.finditer(line):
                found.append((rel, lineno, int(m.group(1))))

    if not found:
        print("FAIL 三个文档里没有任何「当前 N」的 schema 声明——读者会不知道有这条线")
        print(f"\n有不一致（代码 SCHEMA_VERSION={want}）")
        return 1

    ok = True
    for rel, lineno, n in found:
        if n == want:
            print(f"PASS {rel}:{lineno} 声明当前 schema {n}")
        else:
            print(f"FAIL {rel}:{lineno} 声明当前 schema {n}，代码是 {want}——文档落后或超前了")
            ok = False

    print(f"\n{'全部通过' if ok else '有不一致'}（代码 SCHEMA_VERSION={want}，声明 {len(found)} 处）")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
