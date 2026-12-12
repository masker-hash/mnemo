"""记忆本体：写 / 批量写 / 列表 / 单条 / 历史 / 改 / 删（7 条路由）。

2026-12-12（结构收口第十二刀之后的第十三刀）：从 api.create_app 整段搬出来。

为什么单拎这一块：这是「一条记忆长什么样、怎么进来、怎么被改被删」的定义所在。
体检时想知道「写入时到底给 meta 塞了什么、时间戳怎么归一、401 是怎么判的」，
原来要在两千多行的 create_app 里从中间翻；现在在一个文件里，从上往下读一遍就是完整语义。

依赖：store、auth / scoped（两个鉴权档）、隐私三档（guard_write / guard_read）、
客户端身份（client_of / throttle / client_ip_of / clean_source）、
内容守卫（guard_encoding / norm_stamp / note_ignored / too_long_warn / inject_cache_clear）。
路径、参数、状态码、返回字段、错误文案一字未改。
"""
from __future__ import annotations

import contextlib
import logging
from typing import Any

from fastapi import Depends, HTTPException, Query, Request

from .api_models import BatchWriteBody, UpdateBody, WriteBody

log = logging.getLogger("mnemo.api_mem")


def register_mem(app, *, store, auth, scoped, guard_write, guard_read,
                 client_of, throttle, client_ip_of, clean_source,
                 guard_encoding, norm_stamp, note_ignored, too_long_warn,
                 inject_cache_clear) -> None:
    st = store
    # 原名别名：下面整段是从 api.py 原样搬过来的，保留原写法便于逐行对照
    _clean_source = clean_source
    _guard_encoding = guard_encoding
    _norm_stamp = norm_stamp
    _note_ignored = note_ignored
    _inject_cache_clear = inject_cache_clear

    @app.post("/v1/memories")
    def write(body: WriteBody, request: Request, info: dict[str, Any] = Depends(scoped)) -> dict[str, Any]:
        cid = client_of(request)
        throttle(cid)
        _guard_encoding(body, cid, request, body.kind)
        # 2026-12-13（0.6.13）：空正文原来会一路走到 store.remember 里抛异常 → HTTP 500。
        # 500 的意思是"服务端出错"，可这明明是调用方写错了，得给 422 + 一句看得懂的话。
        if not (body.content or "").strip():
            raise HTTPException(422, "content 不能为空：一条记忆至少要有正文（纯空白也算空）。"
                                "只想记标题，就把标题也写进 content。")
        body.scope = guard_write(info, body.scope)
        src = _clean_source(body.source if "source" in body.model_fields_set else cid, cid)
        meta = dict(body.meta or {})
        meta.setdefault("client", cid)
        meta.setdefault("client_ip", client_ip_of(request))
        # 2026-12-10（21z）：事件时间归一后落 meta，别再让调用方传了白传。
        _ev_raw = str(body.event_at or body.t or meta.get("event_at") or "").strip()
        if _ev_raw:
            _ev = _norm_stamp(_ev_raw)
            if not _ev:
                raise HTTPException(422, "时间写法不对（event_at/t）：要 2026-11-05 或 "
                                    "2026-11-05T08:00:00Z 这种样子，收到的是 %r" % _ev_raw)
            meta["event_at"] = _ev
        # 2026-11-29：顶层 raw 优先于 meta.raw，调用方写哪个都算
        # T7（2026-12-11）：raw 是调用方给的**逐字原话**，正是 quote 该有的东西。
        # 只有「原话和正文不是同一句」（说明正文是被改写过的）才留痕；
        # 两者相同说明正文本身就是原话，quote 再抄一遍只是噪音。
        _raw_txt = str(body.raw or "").strip()
        if _raw_txt:
            meta["raw"] = _raw_txt
            meta["raw_src"] = "caller"
        res = st.remember(
            body.content, kind=body.kind, scope=body.scope, title=body.title, tags=body.tags,
            source=src, actor=body.actor or ("" if cid.startswith("unknown") else cid),
            importance=body.importance, pinned=body.pinned,
            meta=meta, dedupe=body.dedupe,
            quote=(_raw_txt if _raw_txt and _raw_txt != body.content.strip() else ""),
        )
        _inject_cache_clear()
        if isinstance(res, dict):
            res.update(too_long_warn(body.content, body.kind))
            if meta.get("event_at"):
                res["event_at"] = meta["event_at"]      # 写进去的时间要回显，不然又像没生效
        return res

    @app.post("/v1/write", include_in_schema=False)
    def write_alias(body: WriteBody, request: Request,
                    info: dict[str, Any] = Depends(scoped)) -> dict[str, Any]:
        """别名口：一些桌面客户端（千问 / AutoClaw 早期版本）打的是 /v1/write。

        2026-11-29 补：主口原本没有这个路径，千问脚本打上去是 404，
        但脚本只判 ok 字段，看不出错，等于写入静默失败。
        这里直接复用 /v1/memories 的实现，行为完全一致（含 raw）。
        """
        return write(body, request, info)

    @app.post("/v1/memories/batch")
    def write_batch(body: BatchWriteBody, request: Request, info: dict[str, Any] = Depends(scoped)) -> dict[str, Any]:
        cid = client_of(request)
        out = []
        # 2026-12-10（S5-5）：「N 条一个事务」。原来每条 remember 内部各提交一次，
        # 20 条串行实测只有 7.5 条/秒（单条 133ms，dist 就是 WAL 提交开销）。
        # 改成循环内不提交、结束时统一提交一次；中途某条报错只丢它自己（异常在这里被捕获，
        # 事务不受影响），提交失败才整体回滚。语义与逐条提交的差别只有"原子粒度"这一项。
        for item in body.items:
            throttle(cid)
            _guard_encoding(item, cid, request, item.kind)
            try:
                item.scope = guard_write(info, item.scope)
                # 2026-12-13（0.6.13）：空正文先在 API 层挡掉，别让它变成 500。
                # 批量里单条挡：只把这一条记成 error，其余照常写（与时间写错的处理一致）。
                if not (item.content or "").strip():
                    raise HTTPException(422, "content 不能为空：一条记忆至少要有正文（纯空白也算空）。")
                src = _clean_source(item.source if "source" in item.model_fields_set else cid, cid)
                meta = dict(item.meta or {})
                meta.setdefault("client", cid)
                meta.setdefault("client_ip", client_ip_of(request))
                _ev_raw = str(item.event_at or item.t or meta.get("event_at") or "").strip()
                if _ev_raw:
                    _ev = _norm_stamp(_ev_raw)
                    if not _ev:
                        raise HTTPException(422, "时间写法不对（event_at/t）：要 2026-11-05 这种样子，"
                                            "收到的是 %r" % _ev_raw)
                    meta["event_at"] = _ev
                _raw_txt = str(item.raw or "").strip()
                if _raw_txt:
                    meta["raw"] = _raw_txt
                    meta["raw_src"] = "caller"
                got = st.remember(item.content, kind=item.kind, scope=item.scope, title=item.title,
                                  tags=item.tags, source=src, actor=item.actor or ("" if cid.startswith("unknown") else cid),
                                  importance=item.importance, pinned=item.pinned, meta=meta,
                                  dedupe=item.dedupe, defer_commit=True,
                                  quote=(_raw_txt if _raw_txt and _raw_txt != item.content.strip() else ""))
                if isinstance(got, dict):
                    got.update(too_long_warn(item.content, item.kind))
                    if meta.get("event_at"):
                        got["event_at"] = meta["event_at"]
                out.append(got)
            except Exception as exc:
                out.append({"error": str(exc)})
        with contextlib.suppress(Exception):
            st.db.commit()
        return {"results": out}

    @app.get("/v1/memories")
    def list_memories(
        request: Request,          # 2026-12-10：只为了看「多带了哪些不认识的参数」
        scope: str | None = None,
        kind: str | None = None,
        state: str = "active",
        limit: int = Query(50, ge=1, le=500),
        offset: int = 0,
        order: str = "updated_at",
        info: dict[str, Any] = Depends(scoped),
    ) -> dict[str, Any]:
        allowed = {"updated_at", "created_at", "importance", "last_access_at", "access_count"}
        if order not in allowed:
            raise HTTPException(422, f"order must be one of {sorted(allowed)}")
        scope = guard_read(info, scope)
        _out = st.list_memories(scope=scope, kind=kind, state=state, limit=limit, offset=offset, order=order)
        # 2026-12-10（21z）：以前传 status=deleted 会被当没听见，照样回 4 条正常记忆、还 200。
        # 不改成 400（怕别的程序多带个缓存参数就被打断），但必须在回体里说清楚哪几个没生效。
        return _note_ignored(_out, request,
                             {"scope", "kind", "state", "limit", "offset", "order"},
                             {"status": "state"})

    @app.get("/v1/memories/{mid}")
    # 2026-12-05 改：默认 touch 从 True 改成 False。
    # 原来读一次详情就 +1 访问计数，口径错在「看了一眼」被当成「复习了一次」：
    # 体检、PATCH 前的回读、人工点开详情全都在刷，属于假热度，会把遗忘曲线的数据喂脏。
    # 口径与 touch_on_inject 统一：只有真被塞进模型上下文才算复习。
    # 真要记录人工查看，显式传 ?touch=true。
    def get_memory(mid: str, touch: bool = False, info: dict[str, Any] = Depends(scoped)) -> dict[str, Any]:
        item = st.get(mid, touch=touch)
        if not item:
            raise HTTPException(404, "没这条记忆（not found）：id 写错了，或者它已经被删掉/归档到别处了。"
                                "要找 id，先 GET /v1/memories 列一遍。")
        # 2026-11-30 修：单条读取 40 条抽样里 27 条 500。
        # 根因不是"读不到"，是返回体里带着 embedding / embedding_large 两个 BLOB，
        # FastAPI 序列化时把 bytes 当字符串解码 → PydanticSerializationError
        # "invalid utf-8 sequence of 1 bytes"。向量是内部索引材料，接口本来就不该吐，
        # 这里统一剔掉所有二进制字段，别一条一条列名字，免得下次又加新列。
        item = {k: v for k, v in item.items()
                if not isinstance(v, (bytes, bytearray, memoryview))}
        if not info["full"] and str(item.get("scope") or "") != info["scope"]:
            # 分区令牌看不见别的分区，连"存在"都不透露
            raise HTTPException(404, "没这条记忆（not found）：当前令牌只看得到 %s 这个域。" % info["scope"])
        return item

    @app.get("/v1/memories/{mid}/history")
    def get_memory_history(mid: str, limit: int = Query(20, ge=1, le=100),
                           include_deleted: bool = False,
                           info: dict[str, Any] = Depends(scoped)) -> dict[str, Any]:
        """#91：看这条记忆以前是什么。只读，不改写入路径。

        权限：分区令牌只能查自己分区的条目，查不到就 404（不透露存在）。
        条目已被硬删时，历史仍可查（历史即墓碑），需显式 include_deleted=1。
        """
        item = st.get(mid, touch=False)
        if item:
            if not info["full"] and str(item.get("scope") or "") != info["scope"]:
                raise HTTPException(404, "not found")
            # 软删条目 st.get() 仍取得到，所以不能靠下面那个 elif 兜。
            if str(item.get("state") or "") == "deleted" and not include_deleted:
                raise HTTPException(404, "not found")
        elif not include_deleted:
            raise HTTPException(404, "not found")
        rows = st.history(mid, limit=limit)
        out = []
        for r in rows:
            out.append({k: v for k, v in r.items()
                        if not isinstance(v, (bytes, bytearray, memoryview))})
        return {"id": mid, "count": len(out), "versions": out}

    @app.patch("/v1/memories/{mid}", dependencies=[Depends(auth)])
    def patch_memory(mid: str, body: UpdateBody) -> dict[str, Any]:
        _inject_cache_clear()
        try:
            return st.update(mid, **{k: v for k, v in body.model_dump().items() if v is not None})
        except KeyError:
            raise HTTPException(404, "not found")

    @app.delete("/v1/memories/{mid}", dependencies=[Depends(auth)])
    def delete_memory(mid: str, hard: bool = False) -> dict[str, Any]:
        # 2026-11-30 硬删闸：API 层禁止物理删除（不留墓碑）。软删照常留墓碑。
        # 物理清除只保留容器内部 gc（mnemo.forget scheduler）一条路。
        _inject_cache_clear()
        if hard:
            raise HTTPException(403, "hard delete disabled via API: soft delete keeps tombstone")
        try:
            return st.forget(mid, hard=hard, reason="api")
        except KeyError:
            raise HTTPException(404, "not found")
