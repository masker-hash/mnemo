"""HTTP 服务：REST + MCP(HTTP) + 健康检查 + 简易首页。

部署形态：单进程 uvicorn，绑 0.0.0.0:7788，Bearer Token 门禁。
跨平台调用示例：
  Windows / macOS / 手机 Termux / 任意语言  →  POST http://nas:7788/v1/search
  Claude Desktop / Cursor / Windsurf        →  MCP http://nas:7788/mcp
"""
from __future__ import annotations

import contextlib
import hmac
import json
import logging
import os
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response, StreamingResponse

from . import vis_filter as vis
from . import inject as _inject
from . import modelops as _model
from . import profile as _profile
from .config import Settings
from .db import SCHEMA_VERSION as _SCHEMA_VERSION
from .version import VERSION as _VERSION
from .mcp_server import handle_rpc, TOOLS
from .store import MemoryStore
from .panel_ops import panel_agg as _panel_agg
from .pages import register_pages
from .api_ops import register_ops
from .api_resume import register_resume
from .api_auth import Identity
from .api_short import register_short
from .api_model import register_model
from .api_review import register_review
from .api_mem import register_mem
from .api_search import register_search
from .api_mcp import register_mcp
from .api_vis import register_vis
from .api_health import register_health
from .api_boot import register_boot
from .api_admin import register_admin
from .api_client import make_client_names
from .api_gate import (  # noqa: F401 - 这些名字在 create_app 里直接用
    _guard_encoding,
    _inject_cache_clear,
    _inject_cache_get,
    _inject_cache_key,
    _inject_cache_put,
    _inject_client_label,
    _lossy_text,
    _norm_stamp,
    _note_ignored,
    too_long_warn,
)
from .api_models import (
    WriteBody,
    BatchWriteBody,
    InjectBody,
    UpdateBody,
    SearchBody,
    AssociateBody,
    FeedbackBody,
    InboxIdsBody,
    TraceFeedbackBody,
    RecallBody,
    ShortItem,
    ShortWriteBody,
    ShortRestoreBody,
    ShortTriageBody,
    PlanAdd,
    PlanSet,
    ResolveBody,
    ProfileBody,
    ProfileBulkBody,
    IngestBody,
    ModelTestBody,
    ModelSaveBody,
    ModelEmbedBody,
)

log = logging.getLogger("mnemo.api")

# 管理面板：单文件静态页，随镜像一起发布，访问 /panel 即可




def create_app(settings: Settings | None = None, store: MemoryStore | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    st = store or MemoryStore(settings)
    # 统一日志：保证调度、巩固、遗忘这些后台动作在 docker logs 里可见（排障靠它）
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    app = FastAPI(title="mnemo 自托管长期记忆库", version=_VERSION, docs_url="/docs", redoc_url=None)

    # 2026-12-12（第六刀）：令牌与授权层搬进 mnemo/api_auth.py 的 Identity。
    # 这里保留同名别名，路由上的 Depends(auth) / guard_talker(...) 一字不用改。
    _ident = Identity(settings)
    auth = _ident.auth
    scoped = _ident.scoped
    guard_read = _ident.guard_read
    guard_write = _ident.guard_write
    guard_talker = _ident.guard_talker
    bind_talker = _ident.bind_talker

    # 2026-12-12（第十一刀）：端名识别 / 限速 / 检索闸 / 延迟体检搬进 mnemo/api_client.py。
    # 工厂返回一组函数，下面保留同名别名，全站调用点一字不改。
    _cl = make_client_names(settings)
    _alias = _cl.alias
    _clean_source = _cl.clean_source
    _client_for = _cl.client_for
    client_of = _cl.client_of
    _client_of_raw = _cl.raw_of
    client_ip_of = _cl.ip_of
    throttle = _cl.throttle
    _lat_snapshot = _cl.lat_snapshot
    _search_gate = _cl.search_gate
    _gated = _cl.gated
    # 2026-12-12（第十五刀）：补上 UA 认名。原来这里没有这个别名，MCP 段引用
    # `_ua_client` 必然 NameError（被 try 吞掉），"按浏览器标识认端名"这条兜底
    # 从上线起就没生效过。补上之后 MCP 不自报名字时会按 UA 记成品牌名。
    _ua_client = _cl.ua_client

    # 2026-12-12（第十八刀）：启动期装配（异常响应 / CORS / 只读闸 / 四个中间件 /
    # 调度器与后台线程 / 检索预热 / 画像巡检）搬进 mnemo/api_boot.py。
    # 位置很关键：它必须在「隐私三档」之前注册 —— Starlette 后加的中间件在外层，
    # 顺序变成 CORS → 四道 → 隐私三档，和上线以来一直跑的顺序一致。
    register_boot(app, store=st, settings=settings, client_of=client_of, alias=_alias)

    # 2026-12-12（第十六刀）：隐私三档出口过滤（维护密钥 / 主人白名单 / 响应打码中间件）。
    register_vis(app, settings=settings, vis=vis)

    # ---------------------------------------------------------------- 首页 / 健康
    # ---------------------------------------------------------------- 页面与静态资源
    # 2026-12-12（第三刀）：/ /start /help /who /panel /star /bench /lib 的实现在 mnemo/pages.py。
    # 位置不变，仍先于 API 路由注册。
    register_pages(app, store=st, tools=TOOLS)
    # 2026-12-12（第八刀）：模型配置 9 条路由搬进 mnemo/api_model.py。
    register_model(app, store=st, settings=settings, auth=auth, model_module=_model)

    # 2026-12-12（第十七刀）：健康探针与面板聚合 2 条路由搬进 mnemo/api_health.py。
    # /health 的「绝不阻塞」约定与 12-10 复盘一并搬过去，注册位置不变。
    register_health(app, store=st, settings=settings, auth=auth, panel_agg_impl=_panel_agg,
                    lat_snapshot=_lat_snapshot, profile=_profile,
                    version=_VERSION, schema_version=_SCHEMA_VERSION)

    # 2026-12-12（第十四刀）：检索与联想 6 条路由（search POST/GET、inject POST/GET、associate、feedback）
    # 搬进 mnemo/api_search.py。
    register_search(app, store=st, auth=auth, scoped=scoped, guard_read=guard_read,
                    gated=_gated, alias=_alias, client_of=client_of, client_for=_client_for,
                    note_ignored=_note_ignored, inject=_inject,
                    inject_cache_key=_inject_cache_key, inject_cache_get=_inject_cache_get,
                    inject_cache_put=_inject_cache_put, inject_client_label=_inject_client_label)

    # 2026-12-12（第七刀）：白板 / 日程簿 / 原话归档整段搬进 mnemo/api_short.py。
    # 第十四刀删除检索段时曾把这一行连带删掉（短路由整块消失，路由 74→60），已补回。
    register_short(app, store=st, ident=_ident, client_of=client_of)

    # 2026-12-12（第九刀）：inbox / 召回 / 冲突 / 反馈闭环 9 条路由搬进 mnemo/api_review.py。
    register_review(app, store=st, auth=auth, client_of=client_of, alias=_alias)

    # 2026-12-12（第十三刀）：记忆本体 7 条路由（写/批量/列表/单条/历史/改/删）搬进 mnemo/api_mem.py。
    register_mem(app, store=st, auth=auth, scoped=scoped,
                 guard_write=guard_write, guard_read=guard_read,
                 client_of=client_of, throttle=throttle, client_ip_of=client_ip_of,
                 clean_source=_clean_source, guard_encoding=_guard_encoding,
                 norm_stamp=_norm_stamp, note_ignored=_note_ignored,
                 too_long_warn=too_long_warn, inject_cache_clear=_inject_cache_clear)

    # 2026-12-12（第十刀）：维护 + 状态与策略 12 条路由搬进 mnemo/api_admin.py。
    register_admin(app, store=st, auth=auth)
    register_ops(app, store=st, auth=auth)

    # 2026-12-13（0.6.57）：压缩后的「状态块 + 按序取回」2 条路由。纯新增，不挂既有链路。
    register_resume(app, store=st, auth=auth)

    # 2026-12-12（第十五刀）：MCP over HTTP 2 条路由搬进 mnemo/api_mcp.py。
    register_mcp(app, store=st, scoped=scoped, ua_client=_ua_client, alias=_alias,
                 clean_source=_clean_source, client_of=client_of,
                 handle_rpc=handle_rpc, tools=TOOLS)

    # 2026-12-14：冷启动预热。实测新进程第一枪 search 要 3210 毫秒
    # （onnxruntime session 初始化 + tokenizer 加载 + 词表首次装载），第二枪只要 304 毫秒。
    # 不加这一步的话，容器每次重启后主人的第一句话就得等三秒。
    # 用裸线程而不是 FastAPI 的 startup 钩子，是因为 on_event 在新版已弃用、
    # lifespan 又改不动已创建的 app 对象，这里只需要"进程起来后自己打一枪"。
    def _warmup_once() -> None:
        import time as _t

        _t.sleep(6)                                  # 等端口真正开始接客
        try:
            st.search("预热", k=3, touch=False, trace=False)
            # 2026-12-14 补：只热 search 不够 —— 重启后第一枪 memory_recall 实测 1226 毫秒，
            # 第二枪就掉到 398，差的是 recall 自己那段（画像置顶、别名通道、轨迹落库）。
            # 这里再打一枪完整的 turn 模式召回，把整条路都走热。
            st.recall("预热启动", mode="turn", client="warmup", limit=2)
            logging.getLogger("mnemo.warmup").info("warmup ok")
        except Exception:                            # 预热失败绝不许影响服务
            logging.getLogger("mnemo.warmup").warning("warmup failed", exc_info=True)

    import threading as _threading

    _threading.Thread(target=_warmup_once, daemon=True).start()

    return app


app = None  # uvicorn 用工厂函数启动：uvicorn mnemo.api:create_app --factory


def main() -> None:  # 直接 python -m mnemo.api 时也能起
    import uvicorn

    settings = Settings.from_env()
    logging.basicConfig(level=getattr(logging, settings.log_level.upper(), logging.INFO))
    uvicorn.run(create_app(settings), host=settings.host, port=settings.port, log_level=settings.log_level.lower())


if __name__ == "__main__":
    main()
