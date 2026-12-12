"""白板、日程簿、原话归档：短期记忆这一条线的全部 HTTP 入口。

2026-12-12（结构收口第七刀）：从 api.create_app 整段搬出来（14 条路由、约 205 行）。

为什么单拎这一块：白板/日程是「当下正在发生什么」的唯一入口，也是跨会话记忆的根，
改它最频繁；原来混在两千行的 create_app 里，和长期记忆的增删改查、召回、维护挤在一起。
现在这一段只有一个 register_short，依赖四样：store、身份层（Identity）、端名识别、请求模型。

接口顺序、路径、参数名、返回结构一字未改；`/v1/short/*` 与 `/v1/plan/*` 的鉴权语义
（scoped 令牌、guard_talker 的读侧绑定覆盖、bind_talker 的写侧覆盖）原样照搬。

注意名字：`mnemo/short_ops.py` 是 store 的数据层（ShortMixin），与这个 HTTP 层不是一回事，
所以这里叫 api_short（和 api_ops / api_models / pages 一个族）。
"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import Depends, Query, Request

from .api_models import (
    PlanAdd,
    PlanSet,
    ShortRestoreBody,
    ShortTriageBody,
    ShortWriteBody,
)

log = logging.getLogger("mnemo.api_short")


def register_short(app, *, store, ident, client_of) -> None:
    st = store
    scoped = ident.scoped            # Depends 用绑定方法，语义与原来的闭包一致
    auth = ident.auth
    guard_talker = ident.guard_talker
    bind_talker = ident.bind_talker

    # ------------------------------------------------------------ 短记忆流水（2026-11-27）
    # 公共白板：主令牌、任意分区令牌、本机直连都能读写，不做 scope 隔离。
    # 数据在独立表 short_talk，不参与 /v1/search，只有这四个接口能碰到。

    @app.post("/v1/short/write")
    def short_write(body: ShortWriteBody, info: dict[str, Any] = Depends(scoped)) -> dict[str, Any]:
        items = [it.model_dump() for it in body.items]
        default_client = (body.client or info.get("name") or "").strip()
        default_talker = bind_talker(info, (body.talker or "").strip())
        for it in items:
            if not it.get("client"):
                it["client"] = default_client
            if not it.get("talker"):
                it["talker"] = default_talker
            if not it.get("proj") and (body.proj or "").strip():
                it["proj"] = (body.proj or "").strip()
            if not it.get("session_id") and (body.session_id or "").strip():
                it["session_id"] = (body.session_id or "").strip()
        if not items and (body.client or "").strip():
            return {"written": 0, "note": "no items"}
        return st.short_add(items, timeout_hours=body.timeout_hours,
                            dedupe_full=(str(body.dedupe or "").lower() == "full"))

    # ------------------------------------------------------------ 日程簿（2026-11-27）
    @app.post("/v1/plan/add")
    def plan_add(body: PlanAdd, request: Request,
                 info: dict[str, Any] = Depends(scoped)) -> dict[str, Any]:
        return st.plan_add(day=body.day, item=body.item, time_text=body.time_text,
                           place=body.place, talker=bind_talker(info, body.talker or "owner"),
                           source=(body.source or client_of(request)), note=body.note,
                           status=body.status)

    @app.get("/v1/plan/list")
    def plan_list(from_day: str | None = None, to_day: str | None = None,
                  talker: str | None = None, status: str | None = None,
                  all: bool = False, limit: int = 50,
                  info: dict[str, Any] = Depends(scoped)) -> dict[str, Any]:
        talker, all = guard_talker(info, talker, all)
        return st.plan_list(from_day=from_day, to_day=to_day, talker=talker,
                            all_talkers=all, limit=limit, status=status)

    @app.get("/v1/plan/day")
    def plan_day(day: str, talker: str | None = None,
                 include_inactive: bool = False, all: bool = False,
                 info: dict[str, Any] = Depends(scoped)) -> dict[str, Any]:
        # 单日查本子（C07）：默认只给 status='planned'，已取消/被替换的进 changes，
        # 让调用方能说清"这条是改过的"。只读，不动任何数据。
        talker, all = guard_talker(info, talker, all)
        return st.plan_day(day=day, talker=talker, all_talkers=all,
                           include_inactive=include_inactive)

    @app.post("/v1/plan/{pid}/set")
    def plan_set(pid: int, body: PlanSet,
                 info: dict[str, Any] = Depends(scoped)) -> dict[str, Any]:
        payload = {k: v for k, v in body.model_dump().items() if v is not None}
        return st.plan_set(pid=pid, **payload)

    @app.get("/v1/short/read")
    def short_read(
        limit: int = Query(200, ge=1, le=2000),
        since_hours: float | None = None,
        client: str | None = None,
        only_src: str | None = None,
        skip_src: str | None = None,
        talker: str | None = None,
        include_expired: bool = False,
        all: bool = False,
        role: str | None = None,
        before_id: int | None = None,
        before_ts: str | None = None,
        info: dict[str, Any] = Depends(scoped),
    ) -> dict[str, Any]:
        # all=True 才跨对象全看（导出/排查用）；默认只给 owner 这条线
        # 翻页：before_ts + before_id 一起传（上一页最老那条的 ts 和 id）。
        # 排序键是 ts DESC, id DESC，游标也必须同口径，只传 id 会在补录数据上错位。
        talker, all = guard_talker(info, talker, all)
        return st.short_read(limit=limit, since_hours=since_hours,
                             client=client, only_src=only_src, skip_src=skip_src,
                             talker=talker,
                             include_expired=include_expired,
                             all_talkers=all, role=role,
                             before_id=before_id, before_ts=before_ts)

    @app.get("/v1/short/window")
    def short_window(
        hours: float = 24.0,
        role: str | None = None,
        client: str | None = None,
        only_src: str | None = None,
        skip_src: str | None = None,
        talker: str | None = None,
        all: bool = False,
        max_items: int = Query(5000, ge=1, le=20000),
        after_id: int | None = None,
        info: dict[str, Any] = Depends(scoped),
    ) -> dict[str, Any]:
        """整个时间窗内一条不漏地取回来（2026-11-27 跨端不漏）。

        给跨端同步用：调一次就拿到窗口内全部流水，返回 total/truncated 让调用方
        自己判断有没有漏，不用反复估算 limit。
        """
        talker, all = guard_talker(info, talker, all)
        return st.short_window(hours=hours, role=role, client=client,
                               only_src=only_src, skip_src=skip_src,
                               talker=talker,
                               all_talkers=all, max_items=max_items, after_id=after_id)

    @app.get("/v1/short/board")
    def short_board(
        query: str = "",
        hours: float = 72.0,
        client: str | None = None,
        session: str | None = None,
        lines: int = Query(24, ge=4, le=120),
        cap: int = Query(4500, ge=500, le=12000),
        info: dict[str, Any] = Depends(scoped),
    ) -> dict[str, Any]:
        """渲染好的白板（2026-12-12）：给不走 MCP 的入口一段可直接注入的文本。

        为什么加这个（"每条会话都读到，让他们知道发了什么"）：豆包 / QQ / 人格 这些
        入口原来各自调 /v1/short/read 拼提示，拿到的是裸流水，没有来源标注，也拿不到
        「其他端最近说过的话」那一段。这里直接复用 MCP 的渲染（同一份 _board_text），
        两边看到的东西才是同一份。

        口径：只渲染 owner 这条线（公共白板）；别人（talker=QQ 号）的对话仍走
        /v1/short/read + all=true，不在这里暴露。
        """
        try:
            from mnemo.mcp_server import _board_text
        except Exception:                      # 渲染层不可用时不拖垮接口
            log.exception("short/board: import _board_text failed")
            return {"board": "", "chars": 0, "note": "renderer unavailable"}
        text = _board_text(st, limit=int(lines), hours=float(hours), cap=int(cap),
                           query=str(query or ""),
                           me_client=str(client or info.get("name") or ""),
                           me_session=str(session or ""))
        return {"board": text, "chars": len(text),
                "client": str(client or info.get("name") or ""),
                "session": str(session or ""), "hours": float(hours)}

    @app.get("/v1/short/search")
    def short_search(
        q: str,
        hours: float = 24.0,
        limit: int = Query(20, ge=1, le=200),
        client: str | None = None,
        talker: str | None = None,
        role: str | None = None,
        all: bool = False,
        archive: bool = False,
        info: dict[str, Any] = Depends(scoped),
    ) -> dict[str, Any]:
        """按问句在白板里捞原话（2026-11-27 阶段三）。

        纯文字匹配，不调模型：把问句拆成实词 + 2-gram，按「命中覆盖率 + 整串命中
        + 时间新鲜度」排序。给 QQ 回话用——用户问「我昨天说的那个事」，
        靠它把窗口里翻不到的原话捞出来，再和固定窗口合并去重。
        archive=true 改搜归档表（90 天内的原话）。
        """
        talker, all = guard_talker(info, talker, all)
        return st.short_search(q, hours=hours, limit=limit, client=client, talker=talker,
                               all_talkers=all, role=role, include_archive=archive)

    @app.get("/v1/short/segments")
    def short_segments(
        gap_minutes: float = 30.0,
        limit: int = 40,
        info: dict[str, Any] = Depends(scoped),
    ) -> dict[str, Any]:
        return {"segments": st.short_segments(gap_minutes=gap_minutes, limit=limit),
                "gap_minutes": gap_minutes}

    @app.post("/v1/short/purge")
    def short_purge(apply: bool = True, info: dict[str, Any] = Depends(scoped)) -> dict[str, Any]:
        # apply=false 只报数，用于上线前试跑
        return st.short_purge(apply=apply)

    @app.post("/v1/short/triage", dependencies=[Depends(auth)])
    def short_triage(body: ShortTriageBody) -> dict[str, Any]:
        """白板分诊（2026-11-29）：规则挡垃圾 + 语义查重 + 模型判定（待审池模型定），
        留下的写 inbox 待审，判过的打 triage_at。ids 模式供采集器按轮提炼。"""
        return st.short_triage(apply=body.apply, ids=body.ids, limit=body.limit)

    # ------------------------------------------------------------ 原话归档（2026-11-27 阶段一）
    # 白板到期不再直接物理删除，先搬进 short_archive 留 90 天。
    # 归档只读为主：查历史、捞回来重放。
    @app.get("/v1/short/archive")
    def short_archive(
        day: str | None = None,
        client: str | None = None,
        talker: str | None = None,
        q: str | None = None,
        limit: int = Query(200, ge=1, le=2000),
        all: bool = False,
        info: dict[str, Any] = Depends(scoped),
    ) -> dict[str, Any]:
        talker, all = guard_talker(info, talker, all)
        return st.short_archive_list(day=day, client=client, talker=talker, q=q,
                                     limit=limit, all_talkers=all)

    @app.post("/v1/short/restore")
    def short_restore(body: ShortRestoreBody,
                      info: dict[str, Any] = Depends(scoped)) -> dict[str, Any]:
        return st.short_restore(aid=body.id, to=body.to, timeout_hours=body.timeout_hours)
