"""状态与策略：/v1/stats、/v1/policy、PUT /v1/policy/{key}。

2026-12-12（结构收口第五刀）：从 api.create_app 搬出来。这一块只读写 policy 表与
统计数，不碰记忆写路径，也不自己做鉴权（用传进来的 auth 依赖）。
policy 出口掩码规则跟着一起搬：它只看键名，与调用者是谁无关。
"""
from __future__ import annotations

from typing import Any

from fastapi import Depends, FastAPI, HTTPException


def register_ops(app: FastAPI, *, store: Any, auth: Any) -> None:
    """注册状态与策略接口。调用点位置保持原顺序（在记忆写路径之后）。"""

    @app.get("/v1/stats", dependencies=[Depends(auth)])
    def stats() -> dict[str, Any]:
        return store.stats()

    @app.get("/v1/policy", dependencies=[Depends(auth)])
    def policy() -> dict[str, Any]:
        # 2026-12-08 T-406：这张表原先整表原样吐出。而专属令牌（_EXTRA_TOKENS）只认人、
        # 不降权，任何一个客户端 GET 一次就能把整库配置连同凭据拿走。实测证据：
        # 2026-12-08 之前 policy 里有一条 persona 的 Bearer 令牌，DSH/豆包/手机都能读到，
        # 拿到就能冒充她往 QQ 推消息。现在出口一律掩码：键名带这些提示词的只回 ***。
        # 要原值只能在容器里直接读库，不进 HTTP。
        _hide = ("token", "secret", "password", "passwd", "credential", "apikey", "api_key")
        got = store.db.policy()
        return {
            k: ("***" if any(h in str(k).lower() for h in _hide) else v)
            for k, v in got.items()
        }

    @app.put("/v1/policy/{key}", dependencies=[Depends(auth)])
    def set_policy(key: str, value: Any, note: str = "") -> dict[str, Any]:
        # 2026-12-04 收口：policy 表曾被 PUT 塞进 5 个没有任何代码读的「野键」
        # （chunk_promote_penalty / chunk_promote_reorder / chunk_slot_dedupe /
        #  profile.prepend_min_score / rule_source_floor）。它们出现在 /v1/policy
        # 列表里、能改、改了零效果——比「报错」更难发现，因为看起来一切正常。
        # 现在只允许改已存在的键；要新增必须先在 store._init_policy 默认表里定义。
        if key not in store.db.policy():
            raise HTTPException(
                status_code=400,
                detail="unknown policy key: %s（新键须先在 store._init_policy 默认表定义）" % key,
            )
        store.db.set_policy(key, value, note=note)
        return {"key": key, "value": value}
