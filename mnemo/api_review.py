"""闸与反馈：待审池（inbox）、召回、冲突、反馈闭环（9 条路由）。

2026-12-12（结构收口第九刀）：从 api.create_app 整段搬出来。

为什么单拎这一块：这九条路由是「记忆怎么进来的、怎么被质疑、怎么被纠正」的全部人工闸口。
体检时想看「一条记忆从候选到进库再到被判错」的完整链路，得在这一千多行里逐段拼；
现在它们在一份文件里，从 inbox 放行 → 召回 → 反馈 → 冲突裁决，顺序读下来就是闭环。
`_audit_inbox` 的留痕（谁放的、放的哪几条、写库失败也不挡主流程）随段一起搬。

依赖：store、auth（全部要求主令牌）、client_of / alias（记「谁放的」）。
路径、参数、状态码、审计 oplog 的字段一字未改。
"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import Depends, HTTPException, Request

from .api_models import InboxIdsBody, RecallBody, ResolveBody, TraceFeedbackBody

log = logging.getLogger("mnemo.api_review")


def register_review(app, *, store, auth, client_of, alias) -> None:
    st = store
    _alias = alias

    # ---------------------------------------------------------------- inbox（闸拦下来的条目）
    @app.get("/v1/inbox", dependencies=[Depends(auth)])
    def inbox_list(status: str | None = "pending", limit: int = 100) -> dict[str, Any]:
        """status 传 all 表示不过滤。"""
        return st.inbox_list(None if (status or "").lower() == "all" else status, limit=limit)

    def _audit_inbox(op: str, request: Request, ids: list[str], res: dict) -> None:
        """待审池的人工放行/丢弃留痕（2026-12-07，T-333）。

        病灶：这两条路由原来只改状态、不写 oplog。今天 DSH 在 15:36 一口气把 10 条
        待审逐条放进来（其中 4 条是规则档），事后想查「谁放的、放的是哪几条」，
        只有 docker logs 里一行 `POST /v1/inbox/promote 200`，IP 还得自己比对。
        写库失败也绝不挡主流程——审计是旁路，不能反过来把放行搞挂。
        """
        try:
            st.db.oplog(op, "", {
                "ids": ids[:20],
                "count": len(ids),
                "n": res.get("promoted") or res.get("dropped") or 0,
                "client": client_of(request),
                "ip": (request.client.host if request.client else "-"),
            }, actor="api")
        except Exception:
            pass

    @app.post("/v1/inbox/promote", dependencies=[Depends(auth)])
    def inbox_promote(request: Request, body: InboxIdsBody | None = None,
                      ids: str | None = None) -> dict[str, Any]:
        targets = ids.split(",") if ids else (body.ids if body else [])
        targets = [t.strip() for t in targets if t.strip()]
        if not targets:
            raise HTTPException(422, "missing ids")
        res = st.inbox_promote(targets)
        _audit_inbox("inbox_promote_api", request, targets, res)
        return res

    @app.post("/v1/inbox/drop", dependencies=[Depends(auth)])
    def inbox_drop(request: Request, body: InboxIdsBody | None = None,
                   ids: str | None = None) -> dict[str, Any]:
        targets = ids.split(",") if ids else (body.ids if body else [])
        targets = [t.strip() for t in targets if t.strip()]
        if not targets:
            raise HTTPException(422, "missing ids")
        res = st.inbox_drop(targets)
        _audit_inbox("inbox_drop_api", request, targets, res)
        return res

    @app.post("/v1/inbox/expire", dependencies=[Depends(auth)])
    def inbox_expire(apply: bool = False) -> dict[str, Any]:
        return st.inbox_expire(apply=apply)

    # ---------------------------------------------------------------- 召回 / 冲突
    @app.post("/v1/recall", dependencies=[Depends(auth)])
    def recall(body: RecallBody, request: Request) -> dict[str, Any]:
        """四端统一召回入口：内部完成取句、混合检索、阈值过滤、渲染。"""
        return st.recall(
            body.text, mode=body.mode,
            client=(_alias(body.client) if body.client else client_of(request)),
            limit=max(1, min(body.limit, 8)), min_sim=body.min_sim, k=body.k,
        )

    # ---------------------------------------------------------------- 反馈闭环
    @app.post("/v1/recall/feedback", dependencies=[Depends(auth)])
    def recall_feedback(body: TraceFeedbackBody) -> dict[str, Any]:
        """回传本轮实际用到了哪几条：只认 trace 里出现过的 id。"""
        try:
            return st.recall_feedback(
                body.trace_id, body.used, verdict=body.verdict, note=body.note, weight=body.weight
            )
        except KeyError:
            raise HTTPException(404, "trace not found")

    @app.get("/v1/feedback/stats", dependencies=[Depends(auth)])
    def feedback_stats(days: int = 7) -> dict[str, Any]:
        return st.feedback_stats(days=days)

    @app.get("/v1/conflicts", dependencies=[Depends(auth)])
    def conflicts(status: str | None = "pending", limit: int = 50) -> dict[str, Any]:
        return st.list_conflicts(status=status, limit=max(1, min(limit, 200)))

    @app.post("/v1/conflicts/{cid}/resolve", dependencies=[Depends(auth)])
    def resolve_conflict(cid: str, body: ResolveBody, request: Request) -> dict[str, Any]:
        try:
            return st.resolve_conflict(cid, body.action, by=body.by or client_of(request))
        except KeyError:
            raise HTTPException(404, "conflict not found")
        except ValueError as exc:
            raise HTTPException(422, str(exc))
