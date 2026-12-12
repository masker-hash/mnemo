"""维护与状态：增长、回收、画像、灌库、导出（12 条路由）。

2026-12-12（结构收口第十刀）：从 api.create_app 整段搬出来。

为什么单拎这一块：这十二条是「动手改库」的那一类——`/v1/grow` 跑巩固、`/v1/gc`
清垃圾与过期、`/v1/profile*` 写画像、`/v1/ingest` 灌原文、`/v1/backfill` 补词、
`/v1/export` 整库导出。它们都要求主令牌，都不会在正常对话里被调到，
但一旦被调到就是全库动作。放在装配函数里，读的人在翻到之前完全不知道这些口存在。

`_ckpt_wal`（把 -wal 合回主库、报告前后体积）和 `_check_source_id`（来源号合法性）
这两个辅助函数随段一起搬，语义未动。端点、参数、状态码、oplog 字段一字未改。

注意：`register_ops`（/v1/stats、/v1/policy）仍由 api.py 装配时注册，不在这份文件里。
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any

from fastapi import Depends, HTTPException, Query
from fastapi.responses import StreamingResponse

from .api_models import IngestBody, ProfileBody, ProfileBulkBody

log = logging.getLogger("mnemo.api_admin")


def register_admin(app, *, store, auth) -> None:
    st = store

    # ---------------------------------------------------------------- 维护
    @app.post("/v1/grow", dependencies=[Depends(auth)])
    def grow(reason: str = "api", dry: bool = False) -> dict[str, Any]:
        try:
            return st.try_grow(reason=reason, dry=dry)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    def _ckpt_wal(store_obj: Any, tag: str) -> dict[str, Any]:
        """把 -wal 合并回主库，返回合并前/后的体积（MB）。

        2026-12-10（题库线 21ad）：WAL 平时靠 scheduler 到 40MB 才截断，小库一辈子碰不到；
        但写完一批数据、做备份、看「库多大」时，几 MB 的 -wal 就足够让人误判。
        这里做成可随时调的小动作：TRUNCATE 只影响一次写等待，不动任何数据。
        """
        _wal = str(store_obj.db.path) + "-wal"
        before = round(os.path.getsize(_wal) / 1048576.0, 2) if os.path.exists(_wal) else 0.0
        try:
            res = store_obj.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        except Exception as exc:
            return {"before_mb": before, "after_mb": before, "ok": False, "err": str(exc)[:120]}
        after = round(os.path.getsize(_wal) / 1048576.0, 2) if os.path.exists(_wal) else 0.0
        try:
            store_obj.db.oplog("wal_ckpt", tag, {"before_mb": before, "after_mb": after,
                                                 "result": list(res or [])})
        except Exception:
            pass
        # res = (busy, log_pages, checkpointed_pages)；busy=1 说明有读者占着、这次只合了一部分
        busy = int((list(res or [0]) + [0])[0] or 0)
        return {"before_mb": before, "after_mb": after, "ok": True, "busy": busy}

    @app.post("/v1/gc", dependencies=[Depends(auth)])
    def gc(apply: bool = True) -> dict[str, Any]:
        try:
            out = st.try_gc(apply=apply)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        # 2026-12-10（题库线 21ad）：顺手把 WAL 合并回主库。
        # 起因是第五批体检发现 mnemo.db 42.8MB 旁边还挂着 4.3MB 的 -wal：
        # 不丢数据，但「库有多大」看着偏大，做备份时还容易只带走主文件。
        # 放在 /v1/gc 里最自然——用户点「清理」时一起合并，不必再记一个动作。
        try:
            if isinstance(out, dict):
                out["wal"] = _ckpt_wal(st, "gc")
        except Exception as exc:            # 合并失败不影响清理结果
            log.warning("wal checkpoint in gc failed: %s", exc)
        return out

    # ---------------------------------------------------------------- 状态与策略
    # 2026-12-12（第五刀）：stats / policy 的实现在 mnemo/api_ops.py。
    _SID_BAD_CACHE: dict[str, bool] = {}

    def _check_source_id(sid: str) -> tuple[str, str]:
        """档案的 source_id 必须是真的、还活着的记忆 id（T-255）。

        起因：通讯录导入整批把来源写成批次名 vcf-20261206，不是 mem_xxx。
        这类档案永远回不到原文，「这条事实从哪来」变成一句空话。
        规则：空值放行（表示本来就无来源）；不像 mem_ 开头、或库里查不到、
        或状态已是 deleted → 置空并回一句 warn，不硬拒（避免打断导入脚本）。
        """
        v = (sid or "").strip()
        if not v:
            return "", ""
        if not v.startswith("mem_"):
            return "", f"source_id 不像记忆 id（{v[:20]}），已置空：档案要能回到原文"
        ok = _SID_BAD_CACHE.get(v)
        if ok is None:
            try:
                rows = st.db.q("SELECT state FROM memory WHERE id = ?", (v,))
                ok = bool(rows) and rows[0]["state"] != "deleted"
            except Exception:
                ok = True          # 查询出错时放行，宁可少拦
            _SID_BAD_CACHE[v] = ok
        if not ok:
            return "", f"source_id 指向的记忆不存在或已删除（{v}），已置空"
        return v, ""

    @app.post("/v1/profile", dependencies=[Depends(auth)])
    def add_profile(body: ProfileBody) -> dict[str, Any]:
        body.source_id, warn = _check_source_id(body.source_id)
        try:
            res = st.profile_upsert(**body.model_dump())
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if warn and isinstance(res, dict):
            res = dict(res, warn=warn)
        return res

    @app.post("/v1/profile/bulk", dependencies=[Depends(auth)])
    def add_profile_bulk(body: ProfileBulkBody) -> dict[str, Any]:
        written, errs = 0, []
        for it in body.items:
            try:
                it.source_id, _w = _check_source_id(it.source_id)
                if _w:
                    errs.append(f"{it.subject}/{it.attr}: {_w}")
                st.profile_upsert(**it.model_dump())
                written += 1
            except Exception as exc:  # 坏一条不影响整批
                errs.append(f"{it.subject}/{it.attr}: {exc}")
        return {"written": written, "total": len(body.items), "errors": errs[:5]}

    @app.get("/v1/profile", dependencies=[Depends(auth)])
    def list_profile(subject: str = Query(""), limit: int = Query(100)) -> dict[str, Any]:
        return {"items": st.profile_list(subject, limit)}

    @app.post("/v1/ingest", dependencies=[Depends(auth)])
    def ingest(body: IngestBody) -> dict[str, Any]:
        try:
            return st.ingest(
                body.text, title=body.title, scope=body.scope, source=body.source, force=body.force
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/v1/backfill", dependencies=[Depends(auth)])
    def backfill() -> dict[str, Any]:
        n = st.backfill_embeddings()
        rows = st.db.vec_rebuild() if st.db.vec_ready else 0
        return {"embedded": n, "vector_rows": rows}

    @app.get("/v1/export", dependencies=[Depends(auth)])
    def export(limit: int = 0) -> StreamingResponse:
        # 直接返回 NDJSON，便于跨平台一键拉走（数据主权：随时能把记忆带走）。
        # 2026-12-12（发布审计）：原来把整库拼进 io.StringIO 再一次性返回，
        # 14,725 条实测 55.23MB / 3.18s，1GiB 的 NAS 上内存会瞬顶（字符串还要再占一份）；
        # 而且 limit 参数写在签名里、函数体根本没用，前端"只读前 5 行就断开"其实拉了整库。
        # 现在逐行 yield：客户端读够就断，服务端也跟着停（生成器被丢弃即停）。
        # limit 只限制记忆条数；限了量就不再跟出边——语义是"给我看几条"，不是"再塞一万条边"。
        lim = max(0, int(limit or 0))

        def stream():
            # 按 256 行攒一批再 yield。为什么不逐行 yield：StreamingResponse 的同步生成器
            # 每取一项都要过一次线程池（anyio），27k 行会多出 27k 次线程跳转，
            # 实测全量导出从 3.2s 掉到 12.7s；攒批后回到同一量级，内存仍是一个批次的大小。
            batch: list[str] = []

            def flush():
                if batch:
                    chunk = "".join(batch)
                    batch.clear()
                    return chunk
                return ""

            sql = "SELECT * FROM memory" + (" LIMIT ?" if lim else "")
            for row in st.db.q(sql, (lim,) if lim else ()):
                d = dict(row)
                d.pop("embedding", None)
                d.pop("embedding_large", None)  # 大向量同样是 bytes，漏了必 500
                batch.append(json.dumps({"type": "memory", **d}, ensure_ascii=False) + "\n")
                if len(batch) >= 256:
                    yield flush()
            if lim:
                yield flush()
                return
            for row in st.db.q("SELECT * FROM edge"):
                batch.append(json.dumps({"type": "edge", **dict(row)}, ensure_ascii=False) + "\n")
                if len(batch) >= 256:
                    yield flush()
            yield flush()

        return StreamingResponse(stream(), media_type="application/x-ndjson")
