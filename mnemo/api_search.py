"""检索与联想：search（POST/GET）、inject（POST/GET）、associate、feedback（6 条路由）。

2026-12-12（结构收口第十四刀）：从 api.create_app 整段搬出来。

为什么单拎这一块：这六条是「记忆怎么被拿出来用」的全部出口。体检时想知道
「group 频道为什么看不到主人私事、45 秒注入缓存是怎么命中又怎么被跳过的、
limit 和 k 到底谁优先」，原来要在 create_app 中间翻；现在从 search → inject →
associate → feedback 顺序读，就是一条完整的取用链路。

依赖：store、两个鉴权档（scoped / auth）、隐私三档 guard_read、检索闸 gated、
客户端身份（client_of / client_for / alias）、注入缓存四件（key/get/put/clear 由 api_gate 提供）、
inject 构建器与渲染器、忽略参数说明。
路径、参数、状态码、字段、错误文案一字未改。
"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import Depends, HTTPException, Request

from .api_models import AssociateBody, FeedbackBody, InjectBody, SearchBody

log = logging.getLogger("mnemo.api_search")


def register_search(app, *, store, auth, scoped, guard_read, gated, alias, client_of,
                    client_for, note_ignored, inject, inject_cache_key,
                    inject_cache_get, inject_cache_put, inject_client_label) -> None:
    st = store
    _gated = gated

    def _mark_conf(out: dict[str, Any]) -> dict[str, Any]:
        """给检索结果加「自己承不承认没有」这一档（lvl 与 confident）。

        2026-12-12（0.30 评测）：假题维度原来测不了 —— /v1/search 永远返回前 k 条，
        「给了条目」和「知道没有」在响应里长得一样。这里按第一条的余弦相似度
        分档：低于门槛就把第一条标 lvl=2（很可能没有），并给整体打 confident=false。
        门槛默认 0.515，可用 policy 的 `search.reject_sim` 覆盖；设 0 关闭本功能
        （关掉后行为与加这行之前逐字一致）。

        依据（同一批 96 道实测）：真题第一条余弦中位 0.602、假题 0.474；
        门槛 0.515 时假题拦下 9/14、真题误伤 4/82 —— 这是 ROC 上净收益最大的点。
        只标记不改条数：给不给条目仍由调用方决定，避免悄悄改检索行为。
        """
        try:
            thr = float(st.db.policy().get("search.reject_sim", 0.515) or 0.0)
        except Exception:
            thr = 0.515
        items = out.get("results") or []
        if not items:
            if items == [] and out.get("query"):
                out.setdefault("confident", True)
            return out
        if thr <= 0:
            return out
        top = max(float(x.get("sim") or 0) for x in items)
        out["confident"] = top >= thr
        out["conf_thr"] = thr
        if top < thr:
            items[0]["lvl"] = 2
        return out
    _alias = alias
    _note_ignored = note_ignored
    _client_for = client_for
    _inject = inject
    _inject_cache_key = inject_cache_key
    _inject_cache_get = inject_cache_get
    _inject_cache_put = inject_cache_put
    _inject_client_label = inject_client_label

    @app.post("/v1/search")
    def search(body: SearchBody, request: Request,
               info: dict[str, Any] = Depends(scoped)) -> dict[str, Any]:
        body.scope = guard_read(info, body.scope)
        # 2026-12-13：端名先算好，检索耗时按它进 human / scaffold 两池（见 api_client.gated）
        _cli = _alias(body.client) if body.client else client_of(request)
        _o = _gated(lambda: st.search(
            body.query, k=(body.limit or body.k), scope=body.scope, kinds=body.kinds,
            include_archived=body.include_archived, include_superseded=body.include_superseded,
            mode=body.mode, explain=body.explain, touch=body.touch,
            include_raw=body.include_raw, as_of=body.as_of,
            include_ext=body.include_ext,
            # 2026-12-04（W1-#072）：显式要了才落轨迹，见 SearchBody 里的说明
            trace=body.trace, client=_cli,
            with_profile=True), client=_cli)
        return _mark_conf(_o)

    @app.get("/v1/search")
    def search_get(request: Request, q: str, k: int = 8, limit: int | None = None,
                   scope: str | None = None, mode: str = "hybrid",
                   include_ext: bool | None = None,   # T-407：不传=按问句自动判
                   info: dict[str, Any] = Depends(scoped)) -> dict[str, Any]:
        scope = guard_read(info, scope)
        # 2026-12-10（21z）：POST 那边声明了 limit 是 k 的别名，GET 这边以前没这个口，
        # 传 limit=3 就被静默忽略、按默认 k 回一堆。现在两个都认，limit 优先。
        if limit is not None:
            k = max(1, int(limit))
        _out = _gated(lambda: st.search(q, k=k, scope=scope, mode=mode, with_profile=True,
                                        include_ext=include_ext), client=client_of(request))
        _mark_conf(_out)
        return _note_ignored(_out, request,
                             {"q", "k", "limit", "scope", "mode", "include_ext"}, {})

    @app.post("/v1/inject")
    def inject_post(body: InjectBody, request: Request,
                    info: dict[str, Any] = Depends(scoped)) -> dict[str, Any]:
        """主动注入：所有端统一走这里，不要各自实现门槛逻辑。

        2026-12-03 分域（仿 naturel_gpt：群一份、人一份）：
        channel="group" 只在公共域 + 本群 scope 里查，主人私事一条都不进群；
        channel 为空或 "private" 时与旧行为逐字一致。
        分区令牌（非 full）一律收敛到自己的 scope，不能借 channel/uid 越权读 imprint。
        """
        scope = guard_read(info, body.scope)
        channel, group, uid, scopes = body.channel, body.group, body.uid, body.scopes
        if not info.get("full"):
            channel, group, uid = "", "", ""
            scopes = [info["scope"]]
        _cl = _inject_client_label(_client_for(request, info))
        # 2026-12-12：同 GET 口，x-mnemo-nocache: 1 跳过缓存（诊断/A-B 用）
        _nocache = (request.headers.get("x-mnemo-nocache") or "").strip() not in ("", "0")
        _ck = _inject_cache_key("p", body.query, body.max_n, body.floor, body.max_chars,
                                scope, channel, group, uid, tuple(scopes or ()),
                                _cl, body.mode, body.as_of,
                                body.include_superseded, body.include_ext, body.with_text)
        if not _nocache:
            _hit = _inject_cache_get(_ck)
            if _hit is not None:
                out = dict(_hit)
                out["cached"] = True
                return out
        r = _inject.build(st, body.query, max_n=body.max_n, floor=body.floor,
                          max_chars=body.max_chars, scope=scope, scopes=scopes,
                          channel=channel, group=group, uid=uid,
                          client=_cl, mode=body.mode,
                          as_of=body.as_of, include_superseded=body.include_superseded,
                          include_ext=body.include_ext)
        if body.with_text:
            r["text"] = _inject.render(r)
        if _nocache:
            r["cached"] = False
        else:
            _inject_cache_put(_ck, dict(r))
        return r

    @app.get("/v1/inject")
    def inject_get(q: str, n: int = 3, floor: float = 0.12, chars: int = 600,
                   text: bool = False, channel: str = "", group: str = "", uid: str = "",
                   mode: str = "wide", include_ext: bool | None = None,
                   scope: str = "",
                   request: Request = None,  # type: ignore[assignment]
                   info: dict[str, Any] = Depends(scoped)) -> dict[str, Any]:
        ch, gp, ud = channel, group, uid
        if not info.get("full"):
            ch, gp, ud = "", "", ""
        # 2026-12-12（0.30 评测发现）：这个 GET 口原来没有 scope 参数，
        # 调用方写 &scope=bench 会被 FastAPI 静默丢掉，等于"要分域却拿到全库"。
        # POST 口一直有 scope 且走 guard_read，两端口径不一致。
        # 现在补上，走同一个 guard_read；带 scope 时不读缓存（缓存键里没有 scope，
        # 读了会把全库结果当成域内结果返回）。
        _scope = guard_read(info, scope) if scope else ""
        # 2026-12-12：诊断用——x-mnemo-nocache: 1 跳过 45 秒注入缓存。
        # 起因是量注入时 A/B 同一问句、下一档回来仍在 TTL 内，读出上一档结果，
        # 把 n=5/chars=1500 和 n=3/chars=600 混成"逐字相同"，结论差点写反。
        # 只影响读缓存，不改任何检索/打分行为。
        _nocache = ((request.headers.get("x-mnemo-nocache") or "").strip() not in ("", "0") \
            if request is not None else False) or bool(_scope)
        _ck = _inject_cache_key("g", q, n, floor, chars, ch, gp, ud, mode, include_ext, text,
                                _client_for(request, info) if request is not None else "")
        if not _nocache:
            _hit = _inject_cache_get(_ck)
            if _hit is not None:
                out = dict(_hit)
                out["cached"] = True
                return out
        r = _inject.build(st, q, max_n=n, floor=floor, max_chars=chars,
                          scope=_scope, channel=ch, group=gp, uid=ud, mode=mode,
                          client=_client_for(request, info),
                          include_ext=include_ext)
        if text:
            r["text"] = _inject.render(r)
        if _nocache:
            r["cached"] = False
        else:
            _inject_cache_put(_ck, dict(r))
        return r

    @app.post("/v1/associate", dependencies=[Depends(auth)])
    def associate(body: AssociateBody | None = None, id: str | None = None, hops: int = 1, limit: int = 20) -> dict[str, Any]:
        """两种写法都支持：JSON body {"id":..,"hops":..} 或 query ?id=..&hops=..（跨语言客户端更省心）"""
        mid = (body.id if body is not None else None) or id
        if body is not None:
            hops = body.hops
            limit = body.limit
        if not mid:
            raise HTTPException(422, "missing id")
        try:
            return st.associate(mid, hops=hops, limit=limit)
        except KeyError:
            raise HTTPException(404, "not found")

    @app.post("/v1/feedback", dependencies=[Depends(auth)])
    def feedback(body: FeedbackBody) -> dict[str, Any]:
        # 2026-12-01：这个口原来直接调无护栏的 st.feedback()，与 MCP 的 memory_feedback 隔着三道
        # 护栏形成落差（实测 11-29 同一条被 4 秒内打两次 useful，useful_count 被刷到 3）。
        # 现在有两条路：带了 trace_id 就走完整护栏（精确校验那次召回 + 冷却）；
        # 没带 trace_id 的脚本走冷却版本，evidence 和"必须在召回里"这两道仍不加，
        # 因为脚本手上没有用户原话，硬要求会把正常用途挡死。
        if body.trace_id:
            return st.feedback_guarded(
                body.id,
                body.verdict,
                evidence=body.evidence or body.note or "http-feedback",
                note=body.note,
                trace_id=body.trace_id,
                client=body.client,
            )
        try:
            return st.feedback_with_cooldown(
                body.id, body.verdict, query=body.query, note=body.note, weight=body.weight
            )
        except KeyError:
            raise HTTPException(404, "not found")
