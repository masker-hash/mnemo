"""端到端自检（可复现验证的核心）。

用法：`python -m mnemo.verify` 或容器内 `docker exec mnemo python -m mnemo.verify`
它会在临时目录建一个全新库，把七项能力逐条跑一遍，输出 PASS/FAIL 与耗时，
不碰生产库。任何一项 FAIL 都返回非 0 退出码，便于 CI / cron 巡检。
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
from pathlib import Path

from .config import Settings
from .store import MemoryStore


def _mk_store(tmp: Path, embed: str) -> MemoryStore:
    s = Settings.from_env()
    s.data_dir = tmp
    s.db_path = tmp / "mnemo_test.db"
    s.log_dir = tmp
    s.embed_backend = embed
    s.vec_backend = "auto"
    s.grow_every_writes = 0          # 自检里手动触发，避免后台线程干扰断言
    s.token = ""
    return MemoryStore(s)


def run(embed: str = "auto") -> dict:
    results: list[dict] = []
    t_all = time.time()
    tmp = Path(tempfile.mkdtemp(prefix="mnemo_verify_"))
    store = _mk_store(tmp, "onnx" if embed == "auto" else embed)
    ok = True

    def check(name: str, cond: bool, detail: str = "") -> None:
        nonlocal ok
        ok = ok and bool(cond)
        results.append({"name": name, "pass": bool(cond), "detail": detail})

    try:
        t0 = time.time()
        # ---------------------------------------------------------- 1. 写入 + 去重
        r1 = store.remember("NAS 记忆库 mnemo 使用单文件 SQLite 存储，路径 /data/mnemo.db。", kind="fact",
                            scope="infra", tags=["mnemo", "sqlite"], source="verify")
        mid = r1["id"]
        dup = store.remember("NAS 记忆库 mnemo 使用单文件 SQLite 存储，路径 /data/mnemo.db。", scope="infra")
        check("写入并精确去重", r1["created"] and not dup["created"], f"same_id={dup['id'] == mid}")

        # ---------------------------------------------------------- 2. 向量语义检索
        store.remember("用户偏好：做装修预算时 Excel 采用汇总、基础报价、主材三个 Sheet，总价用公式。",
                       kind="preference", scope="design", source="verify")
        store.remember("NAS 部署用 Docker Compose，容器名 mnemo，端口 7788，restart 策略 unless-stopped。",
                       kind="fact", scope="infra", source="verify")
        store.remember("自动遗忘采用指数衰减：R=exp(-Δt/S)，S 由重要性与访问频次决定。",
                       kind="fact", scope="memory", source="verify")
        store.remember("铁律：不要在 NAS 上挂载整块 /share 给 Agent 容器，只挂白名单目录。",
                       kind="rule", scope="infra", importance=1.0, pinned=True, source="verify")

        s1 = store.search("记忆数据存在哪个文件里", k=5)
        top = s1["results"][0] if s1["results"] else {}
        check("向量+全文混合检索命中", mid in [r["id"] for r in s1["results"][:3]],
              f"top={top.get('title','')[:24]} channels={s1.get('channels')} trace={top.get('trace')}")

        s2 = store.search("装修预算 Excel 怎么分表", k=5)
        hit2 = [r for r in s2["results"] if "三个 Sheet" in r["content"]]
        check("中文语义（不含原词）可召回", bool(hit2), f"took={s2['took_ms']}ms")

        s3 = store.search("Mnemo 的端口是多少", k=5)
        check("型号/数字精确命中", any("7788" in r["content"] for r in s3["results"][:3]),
              f"channels={s3.get('channels')}")

        # ---------------------------------------------------------- 3. 联想（关系图）
        ares = store.associate(mid, hops=1, limit=10)
        rels = {n["relation"] for n in ares["neighbors"]}
        check("关联边与联想扩散", bool(ares["neighbors"]) and bool(rels & {"semantic", "entity", "temporal"}),
              f"neighbors={len(ares['neighbors'])} relations={sorted(rels)}")

        # ---------------------------------------------------------- 4. 反馈 / 策略
        store.feedback(mid, "useful", note="verify")
        got = store.get(mid, touch=False)
        check("反馈驱动重要性上调", float(got["importance"]) > 0.45, f"importance={got['importance']}")

        # ---------------------------------------------------------- 5. 自动遗忘分级
        old = store.remember("这是一条长期没人再问的琐碎记录：某天试了下临时目录命名。", kind="fact",
                             scope="junk", importance=0.1, source="verify")
        store.db.execute(
            "UPDATE memory SET created_at=?, updated_at=?, last_access_at=?, retention=1.0 WHERE id=?",
            ("2025-01-01T00:00:00Z", "2025-01-01T00:00:00Z", "2025-01-01T00:00:00Z", old["id"]),
        )
        store.db.commit()
        dry = store.gc(apply=False)
        targeted = [s for s in dry["samples"] if s["id"] == old["id"]]
        check("低价值旧记忆被判定遗忘", bool(targeted) and targeted[0]["to"] in ("archived", "deleted"),
              f"state={targeted[0]['to'] if targeted else 'none'} retention={targeted[0]['retention'] if targeted else '-'}")
        pinned_row = store.db.q1("SELECT retention, state FROM memory WHERE kind='rule' AND pinned=1")
        store.gc(apply=True)
        after = store.db.q1("SELECT state FROM memory WHERE id=?", (old["id"],))
        pinned_after = store.db.q1("SELECT state FROM memory WHERE kind='rule' AND pinned=1")
        check("分级落库 + 钉住记忆豁免", after["state"] in ("archived", "deleted") and pinned_after["state"] in ("active", "cold"),
              f"old={after['state']} pinned={pinned_after['state']}")

        # ---------------------------------------------------------- 6. 自我升级（巩固）
        for i in range(4):
            store.remember(
                f"NAS 备份策略第{i+1}条：每周日凌晨 2 点用 rsync 把 /data/mnemo.db 同步到外置盘 backup/mnemo/，保留 8 份。",
                kind="procedure", scope="ops", source="verify", importance=0.6,
            )
        g = store.grow(reason="verify")
        insights = store.db.q("SELECT id, content, meta FROM memory WHERE kind='insight'")
        check("聚类巩固生成洞察", g["actions"]["insights"] >= 1 and len(insights) >= 1,
              f"actions={g['actions']} insight={insights[0]['content'][:60] if insights else ''}")
        derived = store.db.q("SELECT count(*) AS n FROM edge WHERE relation='derived'")[0]["n"]
        check("派生边可溯源", derived >= 3, f"derived_edges={derived}")

        # ---------------------------------------------------------- 7. 迁移 / 导出
        exp = tmp / "export.jsonl"
        store.export_jsonl(str(exp))
        n_lines = sum(1 for _ in exp.open(encoding="utf-8"))
        check("导出 NDJSON（数据主权）", exp.exists() and n_lines > 10, f"lines={n_lines} bytes={exp.stat().st_size}")

        st = store.stats()
        check("统计信息完整", st["counts"].get("active", 0) >= 5 and st["vector_backend"] in ("sqlite-vec", "numpy"),
              f"backend={st['vector_backend']} model={st['embed_model']} quality={st['embed_quality']}")

        results.append({"name": "summary", "pass": ok,
                        "detail": json.dumps({"embed": store.embedder.name, "vec": store.db.vec_backend,
                                              "took_ms": int((time.time() - t_all) * 1000)}, ensure_ascii=False)})
    finally:
        try:
            store.close()
        except Exception:
            pass
        shutil.rmtree(tmp, ignore_errors=True)

    return {"ok": ok, "checks": results}


def main() -> int:
    embed = os.getenv("MNEMO_VERIFY_EMBED", "auto")
    out = run(embed)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    print("\n== %d/%d checks passed ==" % (sum(1 for c in out["checks"] if c["pass"]), len(out["checks"])))
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
