"""隐私三档出口过滤：维护密钥 / 主人端白名单 / 响应打码中间件。

2026-12-12（结构收口第十六刀）：从 api.create_app 整段搬出来。

为什么单拎这一块：这是「同一份库、不同人看到不同内容」的全部规则。三档（public / owner / raw）
写在只读门 7790，主口 7788 以前完全没有——等于前门锁着、后门开着：豆包侧、persona、DSH
走主口能看见全库，包括私密档。这一段的注释本身就是事故复盘（11-27 发现、11-28 收紧），
搬到独立文件后跟规则一起读，不容易被后来的改动稀释。

放行判据的两条关键设计（原样保留）：
1. 不用 IP 白名单——容器走端口映射，源地址一律是 docker 网关，分辨不出是谁；
2. owner 头不单独生效，必须配 x-mnemo-maint（值来自 MNEMO_MAINT_KEY 或 /data/maint_key），
   没配维护密钥时 fail-closed。
"""
from __future__ import annotations

import hmac
import json
import logging
import os

from fastapi import Request
from fastapi.responses import Response

from .config import data_root

log = logging.getLogger("mnemo.api_vis")


def register_vis(app, *, settings, vis) -> dict:
    """注册三档过滤中间件。返回 {allow_owner, bypass} 供调用方复用（诊断/测试）。"""

    # ------------------------------------------------ 隐私三档出口过滤（2026-11-27）
    # 只读门 7790 早就有三档，主口 7788 以前没有，等于前门锁着后门开着：
    # 豆包侧、persona、DSH 走主口能看见全库（含私密档）。这里把出口统一收口。
    # 放行规则（2026-11-28 收紧）：全权令牌 + x-mnemo-vis: raw + 独立的维护密钥。
    #
    # 为什么不用 IP 白名单：容器走端口映射，源地址一律是 docker 网关（172.x），
    # 分辨不出是主人这台 PC 还是别人的机器 —— 那种白名单是自欺。
    # 改成再要一枚"维护密钥"（MNEMO_MAINT_KEY），只在 NAS 的 _secrets 与本机维护脚本里，
    # 全权令牌即使外泄，没有这枚也照样看不到私密档。
    # 没配 MNEMO_MAINT_KEY 时退回旧行为（只认 raw 头），方便平滑上线。
    def _maint_key() -> str:
        """维护密钥：优先环境变量，其次 /data/maint_key 文件。

        走文件是为了不重建容器 —— /app 在镜像里，compose 一 up 就把改过的 api.py 冲掉。
        """
        mk = (os.environ.get("MNEMO_MAINT_KEY") or "").strip()
        if mk:
            return mk
        try:
            with open(os.path.join(data_root(), "maint_key"), "r", encoding="utf-8") as f:
                return f.read().strip()
        except Exception:
            return ""

    # 2026-12-04：owner 端名白名单原来是「每次请求现读环境变量」，
    # 没配 MNEMO_OWNER_CLIENTS 时悄悄退回代码默认值，启动日志里一个字都没有，
    # 出了「主人拿不到 / 别人拿到了」只能靠猜。改成首次判定时打一条，
    # 谁在名单里、值是环境变量还是代码默认，一眼能查。
    _OWNER_CLIENTS_LOGGED = {"done": False}

    def _owner_clients() -> set[str]:
        raw = (os.environ.get("MNEMO_OWNER_CLIENTS") or "").strip()
        src = "env" if raw else "default"
        if not raw:
            raw = "doubao-workbench,doubao"
        allow = set(x.strip() for x in raw.split(",") if x.strip())
        if not _OWNER_CLIENTS_LOGGED["done"]:
            _OWNER_CLIENTS_LOGGED["done"] = True
            log.info("[vis] owner clients = %s (source=%s)", sorted(allow), src)
        return allow

    def _vis_allow_owner(request: Request) -> bool:
        """2026-12-04：owner 档放行判定。
        只认两种来源：client 在 MNEMO_OWNER_CLIENTS 白名单，或显式 owner 头且带维护密钥。
        persona / QQ 群 / 任何没声明的调用方一律拿不到 owner 档条目。

        2026-12-04 收口：原来 `x-mnemo-vis: owner` 只看头名就放行，等于「谁声明自己是
        主人谁就是」。任何能访问 7788 的进程加一行头就能拿到手机号，比 client 白名单
        松得多——而 client 名至少还是个约定。现在改成和 _vis_bypass 同源：
        owner 头必须配 x-mnemo-maint（值取自 MNEMO_MAINT_KEY 或 /data/maint_key）。
        没配维护密钥时不放行（fail-closed），因为「声明即生效」的口子比「少给一条」危险。
        头不成立时不直接 return False，继续走白名单，避免挡住正常端。
        """
        v = (request.headers.get("x-mnemo-vis") or "").strip().lower()
        if v == "owner":
            mk = _maint_key()
            got = (request.headers.get("x-mnemo-maint") or "").strip()
            if mk and got and hmac.compare_digest(got, mk):
                return True
        cli = (request.headers.get("x-mnemo-client") or "").strip()
        if not cli:
            return False
        return cli in _owner_clients()

    def _vis_bypass(request: Request) -> bool:
        if (request.headers.get("x-mnemo-vis") or "").strip().lower() != "raw":
            return False
        mk = _maint_key()
        if mk:
            got = (request.headers.get("x-mnemo-maint") or "").strip()
            if not got or not hmac.compare_digest(got, mk):
                return False
        if not settings.token:
            return False
        authz = request.headers.get("authorization", "")
        tok = authz[7:].strip() if authz.lower().startswith("bearer ") else ""
        tok = tok or request.headers.get("x-mnemo-token", "") or request.query_params.get("token", "")
        if not tok:
            return False
        try:
            return hmac.compare_digest(tok, settings.token)
        except Exception:
            return False

    @app.middleware("http")
    async def _vis_tier_filter(request: Request, call_next):
        response = await call_next(request)
        try:
            if not vis.active() or _vis_bypass(request):
                return response
            if "application/json" not in (response.headers.get("content-type") or ""):
                return response
            chunks = []
            async for chunk in response.body_iterator:
                chunks.append(chunk if isinstance(chunk, bytes) else str(chunk).encode())
            body = b"".join(chunks)
            headers = {k: v for k, v in response.headers.items()
                       if k.lower() not in ("content-length", "content-type")}
            if body:
                try:
                    data = json.loads(body)
                    if "/plan/" in request.url.path:
                        # 日程簿条目不是记忆，没有 id 可查档，只能按文本强特征打码；
                        # 不能走 scrub_payload，否则会被当成未分档的记忆条目乱加 note。
                        data = vis.scrub_plan(data)
                    elif request.url.path.endswith("/mcp"):
                        data = vis.scrub_rpc_result(data, allow_owner=_vis_allow_owner(request))
                    else:
                        data = vis.scrub_payload(data, allow_owner=_vis_allow_owner(request))
                    body = json.dumps(data, ensure_ascii=False).encode()
                except Exception:
                    log.exception("vis filter failed: %s", request.url.path)
            return Response(content=body, status_code=response.status_code,
                            headers=headers, media_type="application/json")
        except Exception:
            log.exception("vis middleware failed: %s", request.url.path)
            return response

    return {"allow_owner": _vis_allow_owner, "bypass": _vis_bypass}
