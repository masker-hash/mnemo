# -*- coding: utf-8 -*-
"""向量层两个静默失败的回归：NULL 不重编码、维度不一致不报错。

为什么单独有这条（2026-12-11 T4 实测踩出来的）：
1. `backfill_embeddings` 的 SQL 原本是 `embed_model != ?`。`embed_model` 为 NULL 时
   `NULL != 'x'` 求值是 NULL，不是 true —— 3957 条跑完返回"写入 0 条"，一条没动也不报错。
2. 换 768 维模型时 vec0 表还是 float[512]。`CREATE VIRTUAL TABLE IF NOT EXISTS` 对
   "表已存在但维度不同"是静默成功的，之后每条 vec_upsert 都撞维度错、只写日志，
   而 /health 依然 ok=True、向量通道悄悄变成 0 条。

这两条都不会让服务挂，只会让它**变笨且不自知**，所以必须钉住。

用法：python scripts/test_embed_guards.py   （失败退出码 1）
"""
import os
import struct
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))


def build(dim: int, data_dir: str):
    os.environ["MNEMO_DATA_DIR"] = data_dir
    os.environ["MNEMO_EMBED"] = "hash"          # 不加载 ONNX，单测要快且可复现
    os.environ["MNEMO_EMBED_DIM"] = str(dim)
    os.environ["MNEMO_SCHEDULER"] = "0"
    from mnemo.config import Settings
    from mnemo.store import MemoryStore
    return MemoryStore(Settings.from_env())


def pack(vals):
    return struct.pack("<%df" % len(vals), *vals)


def case_null_backfill(tmp: str) -> bool:
    st = build(8, tmp)
    rec = st.remember("向量层单测：这条的 embed_model 被人清成 NULL，回填必须能捞到它", embed=False)
    mid = rec["id"]
    st.db.execute("UPDATE memory SET embedding=NULL, embed_model=NULL WHERE id=?", (mid,))
    st.db.commit()
    n = st.backfill_embeddings(limit=50)
    row = st.db.q1("SELECT embedding, embed_model FROM memory WHERE id=?", (mid,))
    ok = n >= 1 and row["embedding"] is not None and row["embed_model"] == st.embedder.name
    print(f"  NULL 行被回填：写入 {n} 条，embed_model={row['embed_model']!r} → {'PASS' if ok else 'FAIL'}")
    st.close()
    return ok


def case_dim_mismatch(tmp: str) -> bool:
    # 先用 8 维建库并写入一条向量，再用 12 维打开同一份库
    st = build(8, tmp)
    rec = st.remember("向量层单测：维度不一致时，写入必须被跳过并留下痕迹", embed=False)
    mid = rec["id"]
    st.db.vec_upsert(mid, pack([0.1] * 8))
    before = st.db.q1("SELECT count(*) c FROM vec_memory")["c"]
    st.close()

    st2 = build(12, tmp)
    mismatch = bool(st2.db.vec_dim_mismatch)
    actual = int(st2.db.vec_dim_actual)
    sk = int(st2.db.vec_skipped)
    st2.db.vec_upsert(mid, pack([0.1] * 12))       # 应被跳过，不抛异常
    after = st2.db.q1("SELECT count(*) c FROM vec_memory")["c"]
    stats = st2.stats()
    flags = stats.get("index_health", {})
    ok = (mismatch and actual == 8 and st2.db.vec_skipped == sk + 1
          and after == before and flags.get("vec_dim_mismatch") is True
          and flags.get("ok") is False)
    print(f"  维度不一致：识别={mismatch} 表内 {actual} 维 / 模型 12 维，"
          f"跳过累计 {st2.db.vec_skipped}，索引行数 {before}→{after}，"
          f"stats.ok={flags.get('ok')} → {'PASS' if ok else 'FAIL'}")
    st2.close()
    return ok


def main() -> int:
    results = []
    # Windows 上临时库还挂着只读连接时删不掉，cleanup 报 PermissionError 会把结论盖掉
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d1:
        print("case 1：embed_model 为 NULL 的条必须被回填")
        results.append(case_null_backfill(d1))
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d2:
        print("case 2：vec0 维度与模型不一致时写入要跳过、stats 要否掉 ok")
        results.append(case_dim_mismatch(d2))
    print("全部通过" if all(results) else "有失败")
    return 0 if all(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
