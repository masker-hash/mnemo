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
from .db import now_iso
from .embed import pack
from .redact import redact_credentials, _USER_PW
from .store import MemoryStore
from .text import content_hash, normalize

# 先粗筛：正文里有这些字样才值得跑正则。2 万条全跑正则会拖慢日报。
CAND = ("-pw", "sshpass", "password", "passwd", "pwd", "密码", "口令", "验证码",
        "token", "api_key", "apikey", "api key", "secret", "bearer", "Bearer",
        "Bearer ", "psn_ro_", "desk_", "mgw-", "sk-", "PRIVATE KEY",
        # 2026-12-12（T36）：粗筛原来没有裸 "key"，于是「智谱 … key：01e28d3e…」
        # 这行在进正则之前就被跳过了 —— 巡检报"命中 0"就是这么来的。
        "key", "密钥")

TABLES = (("memory", "content"), ("memory", "meta"), ("inbox", "content"),
          ("short_talk", "content"), ("short_archive", "content"))


def audit(verbose: bool = False, mask: bool = False) -> dict:
    st = MemoryStore(Settings.from_env())
    q = st.db.q
    scanned = 0
    hits: list[dict] = []
    masked = 0
    failed = 0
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
            if not any(c in v for c in CAND) and not _USER_PW.search(v):
                continue
            try:
                out, kinds = redact_credentials(v)
            except Exception:
                continue
            if not kinds:
                continue
            hits.append({"table": table, "col": col, "rowid": r["rid"],
                         "kinds": sorted(set(kinds))})
            if not mask:
                continue
            try:
                _write(st, table, col, r["rid"], out)
                masked += 1
            except Exception as exc:
                failed += 1
                hits[-1]["err"] = "%s: %s" % (type(exc).__name__, exc)
    if mask and masked:
        st.db.commit()
    out = {"ok": True, "scanned": scanned, "hit": len(hits)}
    if mask:
        out["masked"] = masked
        out["failed"] = failed
    if verbose:
        out["where"] = hits[:40]
    return out


def _write(st, table: str, col: str, rowid: int, text: str) -> None:
    """把脱敏后的正文写回去。memory 要连带重算 norm/hash 并重建向量与 FTS ——
    只改 content 会把明文留在 content_norm 里（巡检只看 content，等于白改）。"""
    if table == "memory" and col == "content":
        mid = q_one(st.db, "SELECT id FROM memory WHERE rowid=?", (rowid,))
        norm = normalize(text)
        vec = st.embedder.encode_one(text, is_query=False)
        st.db.execute(
            "UPDATE memory SET content=?, content_norm=?, content_hash=?, embedding=?, "
            "embed_model=?, revision=revision+1, updated_at=? WHERE rowid=?",
            (text, norm, content_hash(text), pack(vec), st.embedder.name, now_iso(), rowid))
        try:
            st._index_fts(rowid, norm)
            st.db.vec_delete(mid)
            st.db.vec_upsert(mid, pack(vec))
        except Exception:                  # 索引重建失败不能挡住正文脱敏
            pass
        return
    st.db.execute("UPDATE %s SET %s=? WHERE rowid=?" % (table, col), (text, rowid))


def q_one(db, sql: str, params):
    rows = db.q(sql, params)
    if not rows:
        raise RuntimeError("row not found")
    return rows[0][0]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--mask", action="store_true",
                    help="把命中的正文就地脱敏（不可逆，先备份库再跑）")
    a = ap.parse_args()
    try:
        res = audit(a.verbose, a.mask)
    except Exception as exc:                       # 巡检本身出错不能静默
        print(json.dumps({"ok": False, "err": "%s: %s" % (type(exc).__name__, exc)},
                         ensure_ascii=False))
        return 1
    print(json.dumps(res, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
