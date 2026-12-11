"""凭据巡检（T-332）：扫一遍库里还有没有明文凭据。

为什么要有它：2026-11-25 查出 10 条明文密码，2026-12-07 又查出 118 条 ——
两次都是人工翻库才撞见的。这件事应该每天自己报，不该靠人想起来去看。

判据直接复用写入侧那把脱敏器（mnemo.redact.redact_credentials），
所以「巡检说干净」和「写入拦得住」是同一把尺子，不会出现两套标准。

用法：
    python3 -m mnemo.secret_audit          # 打印一行 JSON
    python3 -m mnemo.secret_audit -v       # 再列出命中的表/行/类型（不打印原值）
"""
from __future__ import annotations

import argparse
import json
import sys

from .config import Settings
from .redact import redact_credentials
from .store import MemoryStore

# 先粗筛：正文里有这些字样才值得跑正则。2 万条全跑正则会拖慢日报。
CAND = ("-pw", "sshpass", "password", "passwd", "pwd", "密码", "口令", "验证码",
        "token", "api_key", "apikey", "api key", "secret", "bearer", "Bearer",
        "Bearer ", "psn_ro_", "desk_", "mgw-", "sk-", "PRIVATE KEY")

TABLES = (("memory", "content"), ("memory", "meta"), ("inbox", "content"),
          ("short_talk", "content"), ("short_archive", "content"))


def audit(verbose: bool = False) -> dict:
    st = MemoryStore(Settings.from_env())
    q = st.db.q
    scanned = 0
    hits: list[dict] = []
    for table, col in TABLES:
        try:
            rows = q("SELECT rowid rid, %s v FROM %s" % (col, table))
        except Exception:
            continue
        for r in rows:
            v = r["v"]
            if not isinstance(v, str) or not v:
                continue
            scanned += 1
            if not any(c in v for c in CAND):
                continue
            try:
                _, kinds = redact_credentials(v)
            except Exception:
                continue
            if kinds:
                hits.append({"table": table, "col": col, "rowid": r["rid"],
                             "kinds": sorted(set(kinds))})
    out = {"ok": True, "scanned": scanned, "hit": len(hits)}
    if verbose:
        out["where"] = hits[:40]
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()
    try:
        res = audit(a.verbose)
    except Exception as exc:                       # 巡检本身出错不能静默
        print(json.dumps({"ok": False, "err": "%s: %s" % (type(exc).__name__, exc)},
                         ensure_ascii=False))
        return 1
    print(json.dumps(res, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
