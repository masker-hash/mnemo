# -*- coding: utf-8 -*-
"""状态块与按序取回（2 条路由，0.6.57）。

为什么单开一个文件：这两条路由是「上下文被压缩之后怎么接上」的唯一入口，
和检索、注入、写入都不共用路径。坏了只影响 resume，不影响记忆本身。

约定：
- 块是**临时**的，活 `resume.ttl_s` 秒（默认 1 小时，进程内内存，进程重启即失效）；
- seq 只在一块之内有意义，不追求跨天稳定（原文永远能用记忆 id 取，块只是索引）；
- 两条路由都要主令牌；块里不含任何 scope=persona 的内容（只读 memory 表的 rule/decision/lesson 与白板主人原话）。
"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import Depends, HTTPException

from . import resume as _resume

log = logging.getLogger("mnemo.api_resume")


def register_resume(app, *, store, auth) -> None:
    st = store

    @app.get("/v1/resume", dependencies=[Depends(auth)])
    def resume_block(budget: int | None = None, max_rows: int | None = None) -> dict[str, Any]:
        """压缩后用这个接现场：返回一块 ≤ resume.budget 字节的状态块 + seq 清单。"""
        try:
            return _resume.build_block(st, budget=budget, max_rows=max_rows)
        except Exception as e:  # 绝不能因为状态块把调用方卡死
            log.warning("resume 块构建失败: %s", e)
            return {"block": "【记忆库状态块】构建失败，直接按记忆 id 取原文", "bytes": 0,
                    "rows": [], "error": str(e)}

    @app.get("/v1/resume/{block_id}/{seq}", dependencies=[Depends(auth)])
    def resume_row(block_id: str, seq: int, offset: int = 0) -> dict[str, Any]:
        """按块内序号取回一条原文（单次 ≤ resume.row_cap 字节，超了给 next_offset）。"""
        try:
            return _resume.fetch_row(st, block_id, seq, offset=offset)
        except KeyError as e:
            raise HTTPException(404, str(e).strip("'\""))

    @app.get("/v1/resume/cache", dependencies=[Depends(auth)])
    def resume_cache() -> dict[str, Any]:
        """排障用：现在缓存了几块。"""
        return _resume.cache_info()

    @app.get("/v1/ctx/{mid}", dependencies=[Depends(auth)])
    def ctx_by_id(mid: str, offset: int = 0, cap: int | None = None) -> dict[str, Any]:
        """按记忆 id 续取一段原文（2026-12-13，0.6.58）。

        指针来自「16 KB 闸门」：MCP 那边单条正文超过 `ctx.gate_bytes` 只给开头，
        剩下的用这条路由翻页。单次 ≤ `resume.row_cap`（默认 2,048 字节），给 next_offset。
        """
        try:
            return _resume.fetch_by_id(st, mid, offset=offset, cap=cap)
        except KeyError as e:
            raise HTTPException(404, str(e).strip("'\""))
