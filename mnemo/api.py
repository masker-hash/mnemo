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
from typing import Any, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from . import vis_filter as vis
from . import inject as _inject
from . import modelops as _model
from . import profile as _profile
from .config import Settings
from .mcp_server import handle_rpc, TOOLS
from .store import MemoryStore, SHORT_TTL_HOURS

log = logging.getLogger("mnemo.api")

# 管理面板：单文件静态页，随镜像一起发布，访问 /panel 即可
_PANEL_FILE = Path(__file__).with_name("panel.html")
_HELP_FILE = Path(__file__).with_name("help.html")
_WHO_FILE = Path(__file__).with_name("who.html")
_STAR_FILE = Path(__file__).with_name("star.html")
_STAR_LIB_ALLOW = {"three.min.js", "OrbitControls.js"}   # 星图的两个第三方脚本，白名单，别让它变成任意文件读取


class WriteBody(BaseModel):
    content: str = Field(..., description="记忆正文")
    kind: str | None = None
    scope: str = "default"
    title: str = ""
    tags: list[str] = []
    source: str = "http"
    actor: str = ""
    importance: float | None = None
    pinned: bool = False
    meta: dict[str, Any] = {}
    dedupe: bool = True
    # 2026-11-29（原话通道）：主人说这句话的原始措辞。有就传，
    # 服务端会用它做向量与字面索引材料，并在 meta.raw_src 标成 caller。
    # 不传则服务端拿 content 兜底，标 content 表示「这不是真原话」。
    raw: str = ""
    # 2026-12-10（题库线 21z 体检摸出来的病）：这件事「什么时候发生」原来根本没地方放，
    # 调用方按题库语料传 t 会被 Pydantic 静默丢掉，库里只剩「什么时候写进来」。
    # 现在两个名字都收（t / event_at），归一成 YYYY-MM-DDTHH:MM:SSZ 存进 meta.event_at，
    # 写入回体与单条读取都能看到。只按字面存，不做时区换算（传 +08:00 也请自己先换好）。
    t: str | None = Field(None, description="这件事发生的时间，ISO8601，如 2026-11-05T08:00:00Z")
    event_at: str | None = Field(None, description="同 t，两个名字都收")


class BatchWriteBody(BaseModel):
    items: list[WriteBody]


class InjectBody(BaseModel):
    """主动注入：给一句话，返回该拼进提示词的那几条（见 mnemo/inject.py）。"""
    query: str
    max_n: int = 3
    floor: float = 0.12
    max_chars: int = 600
    scope: str | None = None
    with_text: bool = False   # 要拼好的提示词文字就传 true
    # 2026-12-03 分域（仿 naturel_gpt：群一份、人一份）：
    # channel="group" 只在公共域+本群 scope 里查，私域一条都不给；"private"/空 = 全库，与旧行为一致。
    channel: str = ""
    group: str = ""
    uid: str = ""             # 传了就带"对这个人的印象"（scope='imprint'）
    scopes: list[str] | None = None  # 显式指定可见域，覆盖 channel 的默认白名单
    # 2026-12-03 晚：wide（默认）= 最多 6 条候选、900 字、断层不截断，措辞注明"候选，自己挑"；
    # strict = 老口径 3 条、断层即停。要"严"就传 strict，行为与改动前逐字一致。
    mode: str = "wide"
    # 2026-12-04：半双时态接到注入层。传 ISO 时间点就按"那一刻库里有什么"取，
    # 不传则只看现行（与旧行为逐字一致）。此前只有 /v1/search 有这个参数，
    # 日常对话走 inject 永远看不到历史版本，等于双时态对用户不可见。
    as_of: str | None = None
    include_superseded: bool = False
    # 2026-12-05（B-223）：外挂笔记块默认不进注入，要查笔记显式传 true
    include_ext: bool | None = None   # 2026-12-08 T-407：不传=按问句自动判（store._ext_want），传 true/false 照旧


class UpdateBody(BaseModel):
    content: str | None = None
    importance: float | None = None
    pinned: bool | None = None
    tags: list[str] | None = None
    scope: str | None = None
    state: str | None = None
    # 2026-11-30：允许原地改标题/类型/来源（此前传这三个字段会被静默丢弃）；
    # force 用于 owner 区退役类状态（deleted/archived/superseded/consolidated）的显式放行。
    title: str | None = None
    kind: str | None = None
    source: str | None = None
    force: bool = False
    meta: dict[str, Any] | None = None


class SearchBody(BaseModel):
    query: str
    k: int = 8
    limit: int | None = None  # 兼容常见客户端习惯，别名同 k
    scope: str | None = None
    kinds: list[str] | None = None
    include_archived: bool = False
    include_superseded: bool = False
    # 2026-12-04（#106）：mode 从 str 收紧成白名单。store.search 只认
    # hybrid/vector/keyword，但旧写法传什么进什么 —— 传 "wide" 会静默退化成
    # 既不走向量也不走字面的分支（只剩 like/recent/important），分数掉到 0.09
    # 量级且不报错。诊断 cat3 时就靠这个踩了坑：以为 /v1/search 与 /v1/inject
    # 检索结果不一致，实际是 wide 在 search 层根本不是合法值。
    # "wide" 是 /v1/inject 的配额开关，两个接口同名不同义，别再混淆。
    mode: Literal["hybrid", "vector", "keyword"] = "hybrid"
    explain: bool = True
    touch: bool = False  # P0：读路径默认不写库，access 计数改由 recall_event 后台结算
    # 2026-11-27（C03）：要不要连 meta.raw（判官改写前的原话）一起返回。
    # 默认关 —— 不带这个参数时，返回的键与改动前逐键一致。
    # 只读门（7790）刻意不提供这个参数：原话没脱敏，那道门不该有拿原话的能力。
    include_raw: bool = False
    # 2026-12-03（半双时态）：时间点回看。传了就返回"那一刻有效"的记忆（含当时有效、
    # 现在已被取代的旧版）；不传则与改造前完全一致，只看现行。
    as_of: str | None = None
    # 2026-12-05（B-223，W2 拍板"默认排除 + 显式开关"）：外挂笔记块（scope=ext:*）
    # 默认不进检索。实测 12 个私人口语问句 96 个槽位里 33.3% 被技术文档占掉。
    # 要查笔记就显式传 true（调用侧按问句里"笔记/资料/文档/我以前写的"这类词决定）。
    include_ext: bool | None = None   # 2026-12-08 T-407：不传=按问句自动判（store._ext_want），传 true/false 照旧
    # 2026-12-04（W1-#072）：可选落召回轨迹。
    # 原来 /v1/search 调 store.search 时不传 trace，也不传 client，两者默认都是
    # False/空串 —— 于是这条路的顶层 trace_id 恒为空。客户端拿不到 trace_id，
    # 就没法调 /v1/recall/feedback，反馈闭环对直连 REST 的客户端是断的。
    # MCP 的 memory_search 一直传 trace=True，所以那边一直有 trace_id。
    # 默认 False 是有意的：/v1/search 大量用于排查和调试，全记进去会污染 recall_trace
    # （护栏靠这张表判「这次召回」，混进调试记录会误判）。要反馈就显式传 trace=true。
    trace: bool = False
    client: str = ""


class AssociateBody(BaseModel):
    id: str
    hops: int = 1
    limit: int = 20


class FeedbackBody(BaseModel):
    id: str
    verdict: str = "useful"
    query: str = ""
    note: str = ""
    weight: float = 1.0
    # 2026-12-01：可选。带了 trace_id 就走完整护栏（只认那一次召回 + 冷却）；
    # 不带就退回只做冷却的脚本通道。evidence 供护栏记审计，可留空。
    trace_id: str = ""
    client: str = ""
    evidence: str = ""


class InboxIdsBody(BaseModel):
    """inbox 批量操作：一次给一串 id（也支持 query ?ids=a,b 逗号写法）。"""

    ids: list[str] = []


class TraceFeedbackBody(BaseModel):
    """回传"这轮实际用到了哪几条"：只有 trace 里出现过的 id 才算数。"""

    trace_id: str
    used: list[str] = []
    verdict: str = ""
    note: str = ""
    weight: float = 1.0


class RecallBody(BaseModel):
    """服务端统一召回：客户端只给一句话（或空串走开场包），拿回可直接注入的文本。"""

    text: str = ""
    mode: str = "turn"          # turn | open
    limit: int = 2
    min_sim: float = 0.45
    k: int = 10
    client: str = ""            # 调用方自报身份（dsh/magpie/…），空则用请求头推断


class ShortItem(BaseModel):
    """短记忆流水的一条：谁、在哪个入口、说了什么。"""

    content: str
    role: str = "user"          # user | assistant | system | digest
    client: str = ""            # doubao | workbuddy | dsh | qq
    talker: str = ""            # 这段对话属于谁：QQ 号；豆包/电脑端写 owner
    session_id: str = ""
    seg: str = ""
    ts: str = ""
    meta: dict[str, Any] | None = None
    # 2026-11-30 三级分层：这条属于哪个项目（记忆库/AI图库/工具箱…）。
    # 传了就用传的；不传才按 session_id 查 short_proj_map。
    proj: str = ""


class ShortWriteBody(BaseModel):
    items: list[ShortItem] = []
    client: str = ""            # 整批默认来源：items 里没写 client 的用这个
    talker: str = ""            # 整批默认对象：items 里没写 talker 的用这个
    proj: str = ""              # 整批默认项目：items 里没写 proj 的用这个
    # 2026-11-30 补：整批默认会话号。原来 body 顶层根本没有这个字段，
    # 调用方按文档传了会被静默丢掉 → 条目进库时 session_id 为空 → 项目查不到。
    # （本轮探针实测：顶层传 38456953010700290，落库 session=''，proj 空。）
    session_id: str = ""
    # 2026-11-29：默认改成与 store.SHORT_TTL_HOURS 一致（一年）。原来是 72，
    # 导致所有不显式传 timeout_hours 的入口（QQ、persona、采集器）都只留三天。
    timeout_hours: float = SHORT_TTL_HOURS
    # 2026-12-05 W3：回灌历史时必须开这个。去重窗是 policy.sim.short_dedup_minutes（10 分钟）
    # 且以条目 ts 为准，带原 ts 补老话等于完全没有去重，会整批重复进白板。
    dedupe: str = ""            # "" 默认（10 分钟窗）| "full" 跨整个保留期按内容精确去重


class ShortRestoreBody(BaseModel):
    """把一条原话归档捞回来（2026-11-27 记忆分层阶段一）。

    to=short 回白板重放（默认）；to=inbox 送待审筐等人拍板。
    """
    id: int
    to: str = "short"
    # 同上：捞回白板也按一年算
    timeout_hours: float = SHORT_TTL_HOURS


class ShortTriageBody(BaseModel):
    """白板分诊（2026-11-29「待审池模型定」）：规则 + 模型判定，留下的进 inbox 待审。

    apply=false 试跑只报数（不动 inbox、不打 triage_at）。
    ids 给了就按 id 判（忽略到期窗口，采集器每轮把扫过的 short_id 汇总送来，store 侧封顶 200）；
    不给就照旧挑 lead_hours 内到期的。"""
    apply: bool = False
    ids: list[int] | None = None
    limit: int = 40


class PlanAdd(BaseModel):
    """日程簿（2026-11-27）：定下来的事单独记。"""
    day: str
    item: str
    time_text: str = ""
    place: str = ""
    talker: str = ""
    source: str = ""
    note: str = ""
    status: str = "planned"


class PlanSet(BaseModel):
    status: str | None = None
    day: str | None = None
    time_text: str | None = None
    item: str | None = None
    place: str | None = None
    note: str | None = None


class ResolveBody(BaseModel):
    action: str = "keep_old"    # keep_old | accept_new | dismiss
    by: str = ""


class ProfileBody(BaseModel):
    """事实层写入（P1-B）：一条 subject/attr/value。"""

    subject: str
    attr: str
    value: str
    unit: str = ""
    valid_from: str = ""
    source_id: str = ""
    confidence: float = 0.8


class ProfileBulkBody(BaseModel):
    items: list[ProfileBody]


class IngestBody(BaseModel):
    """长文档摄取（P1-C）：父摘要 + 240~400 字段落，幂等。"""

    text: str
    title: str = ""
    scope: str = "default"
    source: str = "ingest"
    force: bool = False


class ModelTestBody(BaseModel):
    """只测连通，不保存。base 允许带 /v1，也允许直接贴完整端点。"""

    base: str
    model: str
    key: str | None = None
    timeout_s: float = 20.0


class ModelSaveBody(BaseModel):
    """保存语言模型。key 缺省=不动原密钥；传 ""=清空。"""

    base: str
    model: str
    key: str | None = None
    note: str = ""


class ModelEmbedBody(BaseModel):
    """换向量模型。dir 为空时配合 backend=hash 做降级演练（仅测试用）。

    backend=http 时读 base/key/model，并强制要求 consent="同意外发"。
    """

    dir: str = ""
    backend: str = "onnx"
    dim: int | None = None
    confirm: str = ""
    base: str = ""
    key: str | None = None
    model: str = ""
    consent: str = ""


# ---------------------------------------------------------------- 注入短缓存
# 2026-12-06（T-261）：实测 24 小时注入 2533 次、不同问句只有 134 个（重复率 94.7%），
# 每次都要跑一遍完整检索（p50 约 480ms，备份类问句 890ms）。同一个问句短时间反复问，
# 结果没理由重算。默认 45 秒；任何写入把纪元加一，缓存整体失效，避免发旧结果。
_INJECT_CACHE: dict[tuple, tuple[float, dict[str, Any]]] = {}
_INJECT_EPOCH = 0
_INJECT_TTL = 45.0
_INJECT_CACHE_MAX = 256


def _inject_client_label(client: str) -> str:
    """注入端名记账：3 秒内同一个端连打 ≥5 次，判为批量回放，端名加 replay: 前缀。

    2026-12-07（T-263）：昨天 2533 次注入里 2508 次是脚本成串跑（最长一串 236 条），
    但和真人共用一个端名，导致「注入次数」根本没法当使用量看。这里只改记账标签，
    不改权限、不改检索、不改缓存。
    """
    now = time.time()
    arr = _INJECT_BURST.setdefault(client, [])
    arr.append(now)
    # 4 秒窗口、≥3 次即判回放：实测脚本节奏是 1 秒 1 条，原来 5 次/3 秒根本打不上
    # （每条耗时 0.8~1 秒，第 5 次时最早那条已经滑出窗口）。
    while arr and now - arr[0] > 4.0:
        arr.pop(0)
    if len(arr) >= 3 and not client.startswith(("replay:", "test:")):
        return "replay:" + client
    return client


_INJECT_BURST: dict[str, list[float]] = {}


def _inject_cache_key(*parts: Any) -> tuple:
    return (_INJECT_EPOCH,) + parts


def _inject_cache_get(key: tuple) -> dict[str, Any] | None:
    hit = _INJECT_CACHE.get(key)
    if not hit:
        return None
    ts, payload = hit
    if time.time() - ts > _INJECT_TTL:
        _INJECT_CACHE.pop(key, None)
        return None
    return payload


def _inject_cache_put(key: tuple, payload: dict[str, Any]) -> None:
    if len(_INJECT_CACHE) >= _INJECT_CACHE_MAX:
        _INJECT_CACHE.clear()
    _INJECT_CACHE[key] = (time.time(), payload)


def _inject_cache_clear() -> None:
    global _INJECT_EPOCH
    _INJECT_EPOCH += 1
    _INJECT_CACHE.clear()


def create_app(settings: Settings | None = None, store: MemoryStore | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    st = store or MemoryStore(settings)
    # 统一日志：保证调度、巩固、遗忘这些后台动作在 docker logs 里可见（排障靠它）
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    app = FastAPI(title="mnemo 自托管长期记忆库", version="0.0.1", docs_url="/docs", redoc_url=None)

    # 2026-12-10（题库线 21q）：跨站头。起因很具体——
    # 「记忆库评测器.html」是本地单文件页面，用 file:// 打开，想直接问本机这个库；
    # 而本服务一个 CORS 头都不回，浏览器连 GET 都不给发（实测四个接口全 "Failed to fetch"），
    # 于是页面上那条「它有个网址，页面全自动」的路根本走不通，用户只能找 AI 代跑。
    # 现在只对「本机来源」放开：127.0.0.1 / localhost 的任意端口，以及 file:// 页面发来的 "null"。
    # 别的站点（Origin 是 http://xxx.com）仍旧拿不到头，跨站读不了。
    # 安全上不多给东西：库里所有 /v1/* 都要令牌，放开跨站只是让带着令牌的本机页面能发请求。
    # 要关掉就设 MNEMO_CORS=0（容器里已经在用的部署不受影响）。
    # 2026-12-10（21z）：参数越界时回的是框架原文（"Input should be less than or equal to 500"），
    # 调用方看不懂、也不知道上限是多少。统一翻成一句人话，并保留 errors 供程序解析。
    @app.exception_handler(RequestValidationError)
    async def _validation_handler(request: Request, exc: RequestValidationError):
        parts = []
        for e in exc.errors()[:4]:
            loc = ".".join(str(x) for x in (e.get("loc") or []) if str(x) not in ("body", "query"))
            msg = str(e.get("msg") or "")
            typ = str(e.get("type") or "")
            ctx = e.get("ctx") or {}
            if "less_than_equal" in typ or "less_than_equal" in msg:
                msg = "太大了，最多 %s" % ctx.get("le", "")
            elif "greater_than_equal" in typ or "greater_than_equal" in msg:
                msg = "太小了，至少 %s" % ctx.get("ge", "")
            elif "missing" in typ:
                msg = "没给，必须填"
            parts.append("%s：%s" % (loc or "参数", msg))
        return JSONResponse(status_code=422,
                            content={"detail": "参数不对 —— " + "；".join(parts) +
                                               "。每个接口收什么，看 GET /help。",
                                     "errors": exc.errors()})

    if os.environ.get("MNEMO_CORS", "1").strip().lower() not in ("0", "false", "no", "off"):
        from fastapi.middleware.cors import CORSMiddleware
        app.add_middleware(
            CORSMiddleware,
            allow_origins=["null"],
            allow_origin_regex=r"^https?://(127\.0\.0\.1|localhost|\[::1\])(:\d+)?$",
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
            allow_headers=["*"],
            allow_credentials=False,
            max_age=600,
        )

    # 只读网关（2026-12-12 补）：README 一直写着"另起一个只读网关容器"，但代码里没有这个开关。
    # 现在 MNEMO_READONLY=1 就生效：除下面三个"读语义的 POST"外，所有写方法一律 403。
    # 为什么 POST 也算读：search / inject / recall 为了传 JSON 用的是 POST，它们不改库。
    # 注意 /mcp 的 POST 在只读模式下会被挡掉——只读端请用 REST 的三个读接口。
    _READONLY_SAFE_PATHS = ("/v1/search", "/v1/inject", "/v1/recall")

    @app.middleware("http")
    async def _readonly_guard(request: Request, call_next):
        if os.environ.get("MNEMO_READONLY", "").strip().lower() in ("1", "true", "yes", "on"):
            if request.method in ("POST", "PUT", "PATCH", "DELETE"):
                if request.url.path not in _READONLY_SAFE_PATHS:
                    return JSONResponse(
                        {"detail": "只读模式（MNEMO_READONLY=1）：写接口已关闭，只留 search / inject / recall"},
                        status_code=403,
                    )
        return await call_next(request)

    # 2026-12-11（R3）：把"模型总闸"打到启动日志里。
    # llm_url 同时兼任开关（/data/llm_off 存在就清空），不打印的话，改了
    # MNEMO_LLM_URL 却不生效时只能靠猜。只记状态，不记地址和密钥。
    try:
        if getattr(settings, "llm_disabled_by_file", False):
            log.warning("模型总闸：/data/llm_off 存在 → 四个 LLM 模块走回退分支（改 MNEMO_LLM_URL 无效）")
        elif settings.llm_url:
            # 2026-12-12（S21）：把"哪来的"也打出来。面板改过就在 llm.json，
            # 没改过才来自环境变量——排障时这两者要能立刻分开。
            src = "面板保存的 llm.json" if (settings.data_dir / "llm.json").exists() else "环境变量"
            log.info("模型网关：已配置（%s，来源=%s），分诊/判官/摘要/归并可用",
                     settings.llm_url.split("//")[-1][:40], src)
        else:
            log.info("模型网关：未配置 → 分诊/判官/摘要/归并走本地回退，零外网请求")
    except Exception:                       # noqa: BLE001  日志永远不该挡住启动
        pass

    # 请求级收口（第二道网）：sqlite3 是隐式事务，任何一条写路径漏提交，这条连接
    # 就会长期握着 WAL 写锁 —— 服务自身读写正常，外部进程全部写不进（2026-11-24 故障）。
    # 有了这层，漏提交最多活一个请求，而不是活到下次重启。
    @app.middleware("http")
    async def _settle_residual_txn(request: Request, call_next):
        try:
            return await call_next(request)
        finally:
            try:
                st.db.settle(f"{request.method} {request.url.path}")
            except Exception:
                log.exception("settle failed")

    # W3-2026-12-05（B-181）：来源可追溯。来源是宿主机 LAN 回环（网关容器转发后
    # SNAT 的样子）时，把 x-mnemo-client 与 user-agent 原样打一行，用来把
    # "谁在打记忆库"钉到具体程序。只读请求头、不改响应、
    # 不阻塞，异常直接吞掉，最多多几行日志。
    _KNOWN_CLIENTS = {"persona", "digest", "qq", "doubao", "short_qq", "gmem", "imp",
                      "w2", "w3", "w3-hostprobe", "w3-probe-host", "watchdog", "monitor"}

    @app.middleware("http")
    async def _trace_alien_source(request: Request, call_next):
        try:
            _h = (request.client.host if getattr(request, "client", None) else "") or ""
            if _h == "172.29.12.1":
                # W3-2026-12-05（B-192）：W2 07:59 定性后，172.29.12.1 就是宿主回环，
                # 已认识的主体（白名单 client 或 urllib/curl 这类已知脚本 UA）降为 debug，
                # 只有"没见过的主体"才打 info，别把日志淹了。
                _c = (request.headers.get("x-mnemo-client", "") or "-").strip().lower()
                _ua = (request.headers.get("user-agent", "") or "-")[:90]
                _ul = _ua.lower()
                _known = (_c in _KNOWN_CLIENTS
                          or "python-urllib" in _ul or "curl/" in _ul
                          or "wget/" in _ul or "python-requests" in _ul)
                _lvl = log.debug if _known else log.info
                _lvl("alien source: client=%s ua=%r %s %s",
                     _c, _ua, request.method, request.url.path)
        except Exception:
            pass
        return await call_next(request)

    # 2026-12-05（T-1205-52）：检索/注入按端留痕。
    # 只记一行，记的是「请求头里报的端名」：报了记归一后的名字，没报记 unknown
    # （不许再拿来源地址猜成 doubao-pc，那是假数据）。统计口径：
    #   grep 'client-ops' 日志 | 按 client= 计数，就是"每端检索多少次"。
    @app.middleware("http")
    async def _trace_client_ops(request: Request, call_next):
        if request.method == "POST" and request.url.path in ("/v1/search", "/v1/inject", "/v1/recall", "/mcp"):
            try:
                _raw = (request.headers.get("x-mnemo-client") or "").strip().lower() or "unknown"
                _h = ((request.client.host if getattr(request, "client", None) else "") or "").replace("::ffff:", "")
                # 2026-12-06（T-1205-183）：这里原来只调 _alias(_raw)，没走 IP 映射，
                # 于是库里记 pc、日志记 unknown，两处对不上会把人带沟里。
                # 统一改用 client_of（同一套 IP 映射 + test: 前缀），日志与库同口径。
                try:
                    _eff = client_of(request)
                except Exception:
                    _eff = _alias(_raw)
                log.info("client-ops client=%s raw=%s ip=%s ua=%r path=%s",
                         _eff, _raw, _h, (request.headers.get("user-agent") or "-")[:60], request.url.path)
            except Exception:
                pass
        return await call_next(request)

    # 进程内调度：每天 03:30 跑 gc + grow（不依赖 QNAP crontab）
    try:
        from .scheduler import start as _start_scheduler

        _start_scheduler(st)
    except Exception:
        log.exception("scheduler start failed")

    # W3-2026-12-05：二元组倒排保鲜线程（B-155）。
    # 不挂上面那个调度器：它默认 30 分钟一轮，写一次库就要等半小时才重建。
    # 这条线程 5 分钟一轮，只在 policy.like.index.enabled 打开时工作，
    # 失败只记日志，绝不拦住服务起来。
    try:
        from .bgindex import start_refresher as _start_bgindex

        _start_bgindex(st)
    except Exception:
        log.exception("bgindex refresher start failed")

    # T-311（2026-12-07）：把空闲堆还给内核。
    # 现场：RSS 从 380MB 爬到 1.86GB 而 swap 恒为 0 —— 是 glibc arena 攥着不放，
    # 涨到容器上限就开始 swap，检索从 9ms 变成 3 秒，整机 load 冲到 12。
    # 只调 malloc_trim，不改业务逻辑；起不来也只记日志，绝不挡服务。
    try:
        from . import memtrim as _memtrim

        _memtrim.start()
    except Exception:
        log.exception("memtrim start failed")

    # ------------------------------------------------ 检索预热（2026-11-30）
    # 实测：容器重启后第一个 /v1/search 要 2853ms，紧接着同样的查询只要 120ms。
    # 先只预热门模型（encode_one）—— 日志 153ms，首问照样 2853ms，说明瓶颈不在模型。
    # 2.6 秒吃在检索链路自己的首次开销上（向量索引/字面索引首次 mmap、词典首次加载等）。
    # 所以预热必须跑一次完整检索，把这些一次性成本提前吃掉。
    # 用守护线程 + 全兜底：预热失败只是首问慢一点，绝不能挡住服务起来。
    def _prewarm() -> None:
        # W3-2026-12-05（B-166）：原来启动即预热。实测每次重启这一条预热要 5.7~13.6 秒，
        # 把单 worker 的 CPU 与唯一连接占满；persona 重启后 2 秒就要取白板，
        # 正好撞进来报 URLError（06:23:20 那次，日志里 prewarm 06:23:37 结束 9.3s）。
        # 改成：先等 60 秒（错开启动抢跑窗口），load average 超阈值直接跳过。
        # 预热只是让首问快一点，绝不能挡住回话这条主线。
        # 2026-12-05 二次修正（B-166b，W2 判 "load>6 在这台机恒真、预热门等于关死"）：
        # J3455 常态 load1 就在 6~11，一刀切跳过等于永远不预热，问题从"启动卡住"
        # 变成"第一个真人查询卡 7 秒"。改成多轮排空档：每轮隔 60 秒看一次负载，
        # 低于阈值就跑；三轮都没空档时，只要没到硬上限（默认 10）也跑一次
        # —— 一条查询的代价，换首问不再冷启 4~7 秒。
        try:
            delay = float(os.environ.get("MNEMO_PREWARM_DELAY", "30") or 30)
            rounds = max(1, int(float(os.environ.get("MNEMO_PREWARM_ROUNDS", "3") or 3)))
            gap = float(os.environ.get("MNEMO_PREWARM_GAP", "60") or 60)
            try:
                _pv = st.db.policy().get("prewarm.load_max")
            except Exception:
                _pv = None
            limit = float(_pv if _pv not in (None, "") else (os.environ.get("MNEMO_PREWARM_LOAD_MAX", "9") or 9))
            hard = float(os.environ.get("MNEMO_PREWARM_LOAD_HARD", "10") or 10)
            time.sleep(delay)
            load1 = 0.0
            for rd in range(1, rounds + 1):
                try:
                    with open("/proc/loadavg", "r") as f:
                        load1 = float(f.read().split()[0])
                except Exception:
                    load1 = 0.0
                last = rd >= rounds
                if load1 <= limit or (last and load1 <= hard):
                    t0 = time.time()
                    r = st.search("预热 检索 索引", k=3)
                    log.info(
                        "prewarm search done in %dms (%d hits, load1=%.2f, round %d/%d)",
                        int((time.time() - t0) * 1000), len(r.get("results") or []), load1, rd, rounds,
                    )
                    return
                if last:
                    log.info("prewarm skipped: load1=%.2f > hard %.2f (limit %.2f, round %d/%d)",
                             load1, hard, limit, rd, rounds)
                    return
                log.info("prewarm defer: load1=%.2f > %.2f (round %d/%d)", load1, limit, rd, rounds)
                time.sleep(gap)
        except Exception:
            log.exception("prewarm failed (服务不受影响，首次检索会慢一些)")

    threading.Thread(target=_prewarm, name="mnemo-prewarm", daemon=True).start()

    # ------------------------------------------------ 核心画像风险巡检（2026-12-07 T-405）
    # 2026-12-07 T-404 查明：关于主人的那 22 条画像被写在 persona 域，而免疫区只认 owner，
    # 结果是"只看时间不看人"——一年后保留度跌破归档线，归档后检索默认看不见，等于忘了。
    # 存量 32 条已经钉住，但以后新写的还会照原样掉。这里补一双眼睛，不碰任何判定逻辑：
    # 每 7 天算一遍"未来 N 天会跌破归档线的画像类条目"，真有了就推一条到 QQ。
    # 设计取舍：只盯画像类（identity / owner / persona / imprint），不盯技术笔记 ——
    # 技术笔记自然淡出是对的，报了反而是噪音。
    def _core_risk_snapshot(days: int = 90) -> list[dict]:
        from datetime import datetime as _dt, timezone as _tz, timedelta as _td

        from . import forgetting as _F

        pol = st.db.policy()

        def _num(key, default):
            try:
                return float(pol.get(key, default))
            except Exception:                      # noqa: BLE001
                return float(default)

        hl_map = _F.half_life_map(pol)
        base = _num("half_life_days", 180.0)
        imp_bar = _num("immunity_importance", 0.7)
        acc_bar = int(_num("immunity_access", 8))
        acc_min = _num("immunity_access_min_imp", 0.4)
        arch_th = _num("archive_threshold", 0.12)
        when = _dt.now(_tz.utc) + _td(days=days)
        rows = st.db.q(
            "SELECT id, kind, scope, importance, access_count, pinned, state, retention, "
            "created_at, updated_at, last_access_at, deleted_at, meta, content FROM memory "
            "WHERE state='active' AND kind<>'doc_chunk'"
        )
        out = []
        for r in rows:
            d = dict(r)
            scope = str(d.get("scope") or "")
            kind = str(d.get("kind") or "")
            if not (kind == "identity" or scope in ("owner", "persona", "imprint")):
                continue
            if float(d.get("importance") or 0) < 0.5:
                continue
            if _F.is_immune(d, importance_bar=imp_bar, access_bar=acc_bar, access_min_imp=acc_min):
                continue
            hl = _F.half_life_for(kind, hl_map, base)
            if _F.retention_score(d, when, hl, anchor=d.get("last_access_at")) < arch_th:
                out.append({
                    "id": d["id"], "scope": scope, "kind": kind,
                    "importance": float(d.get("importance") or 0),
                    "text": " ".join(str(d.get("content") or "").split())[:60],
                })
        return out

    def _core_risk_once(days: int | None = None) -> dict:
        from datetime import datetime as _dt, timezone as _tz
        if days is None:
            try:
                days = int(st.db.policy().get("core_risk_days", 90))
            except Exception:                      # noqa: BLE001
                days = 90
        risk = _core_risk_snapshot(days)
        now = _dt.now(_tz.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        try:
            st.db.set_meta("core_risk_at", now)
            st.db.set_meta("core_risk_n", str(len(risk)))
            st.db.set_meta("core_risk_ids", json.dumps([x["id"] for x in risk])[:2000])
        except Exception:                          # noqa: BLE001
            log.warning("core risk: 写 meta 失败，巡检结果只在日志里")
        if not risk:
            log.info("core risk: 未来 %d 天没有画像类条目会掉，基线正常", days)
            return {"n": 0, "at": now, "ids": []}
        log.warning("core risk: 未来 %d 天有 %d 条画像会掉 —— %s", days, len(risk),
                    "；".join(x["text"][:20] for x in risk[:4]))
        try:
            need = int(st.db.policy().get("core_risk_alert_n", 3))
        except Exception:                          # noqa: BLE001
            need = 3
        if len(risk) >= need:
            try:
                import urllib.request as _u
                body = json.dumps({
                    "title": "记忆库：有画像快掉了",
                    "text": "未来 %d 天有 %d 条关于主人的记忆会跌破归档线，"
                            "现在钉住还来得及：\n%s" % (
                                days, len(risk),
                                "\n".join("- " + x["text"] for x in risk[:6])),
                }).encode()
                # 端口在本机另一个容器里，127 走不通，必须打宿主地址。
                # 2026-12-08 T-406：令牌不能放 policy 表 —— GET /v1/policy 是整表原样吐出的，
                # 而专属令牌是「认人但不降权」，任何一个客户端拿自己的令牌就能把 persona
                # 的主令牌读走，等于能冒充她用 QQ 说话。改成放 data 目录下的独立文件（0600），
                # HTTP 永远读不到；文件不在就只记日志、不推。
                _hdrs = {"Content-Type": "application/json"}
                _tok = ""
                try:
                    _tok_path = Path(settings.db_path).parent / "core_risk_notify_token"
                    if _tok_path.exists():
                        _tok = _tok_path.read_text(encoding="utf-8").strip()
                except Exception:                  # noqa: BLE001
                    _tok = ""
                if _tok:
                    _hdrs["Authorization"] = "Bearer " + _tok
                else:
                    log.warning("core risk: 没读到推送令牌（data/core_risk_notify_token），本轮只记日志")
                # 2026-12-11（S16）：告警地址不再写死作者家地址。三档：环境变量 →
                # data/persona_notify_url.txt → 空（空就只记日志，不发请求）。
                _notify = os.environ.get("PERSONA_NOTIFY_URL", "")
                if not _notify:
                    try:
                        _np = Path(settings.db_path).parent / "persona_notify_url.txt"
                        if _np.exists():
                            for _line in _np.read_text(encoding="utf-8").splitlines():
                                _s = _line.strip()
                                if _s and not _s.startswith("#"):
                                    _notify = _s
                                    break
                    except Exception:              # noqa: BLE001
                        _notify = ""
                if _notify:
                    req = _u.Request(_notify, data=body, headers=_hdrs)
                    _u.urlopen(req, timeout=8).read()
                    log.info("core risk: 已推送告警")
                else:
                    log.info("core risk: 未配置告警地址（PERSONA_NOTIFY_URL / data/persona_notify_url.txt），只记日志")
            except Exception as exc:               # noqa: BLE001
                log.warning("core risk: 告警推送失败 %s（巡检本身不受影响，结果已在 meta 和日志里）",
                            type(exc).__name__)
        return {"n": len(risk), "at": now, "ids": [x["id"] for x in risk]}

    def _core_risk_loop():
        time.sleep(120)                            # 起来先让预热把检索跑完，别抢资源
        while True:
            try:
                last = str(st.db.get_meta("core_risk_at") or "")
                due = True
                if last:
                    try:
                        from datetime import datetime as _dt, timezone as _tz
                        t0 = _dt.strptime(last[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=_tz.utc)
                        due = (_dt.now(_tz.utc) - t0).total_seconds() >= 7 * 86400
                    except Exception:              # noqa: BLE001
                        due = True
                if due:
                    _core_risk_once()
            except Exception:                      # noqa: BLE001
                log.exception("core risk loop failed（巡检挂了不影响服务）")
            time.sleep(1800)

    threading.Thread(target=_core_risk_loop, name="mnemo-core-risk", daemon=True).start()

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
            with open("/data/maint_key", "r", encoding="utf-8") as f:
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

    # 2026-12-06（T-248）：一个客户端一枚钥匙，钥匙本身就能说明「我是谁」。
    # 起因：AutoClaw 和 CodeBuddy 都在同一台电脑上，来源地址一样，浏览器标识
    # 一个 "node" 一个 "undici"，靠这两样分不开，「谁在用」页上糊成一团 "pc"。
    # 这里读 /data/extra_tokens.json（{"autoclaw": "<令牌>", ...}）。
    # 专属令牌的权限等同主令牌，只是多带一个名字——这是主人自己机器上的分工。
    def _load_extra_tokens() -> dict:
        _p = os.environ.get("MNEMO_EXTRA_TOKENS_FILE") or str(
            Path(settings.db_path).parent / "extra_tokens.json")
        try:
            _obj = json.loads(Path(_p).read_text(encoding="utf-8"))
            return {str(v).strip(): str(k).strip().lower() for k, v in _obj.items() if v}
        except Exception:
            return {}

    _EXTRA_TOKENS = _load_extra_tokens()
    if _EXTRA_TOKENS:
        log.info("extra-tokens loaded: %s", ", ".join(sorted(_EXTRA_TOKENS.values())))

    def auth(request: Request) -> None:
        if not settings.auth_required:
            return
        if not settings.token:
            # 没设 token 时只允许本机访问，避免把记忆库裸奔到局域网
            client = request.client.host if request.client else ""
            if client in ("127.0.0.1", "::1", "localhost"):
                return
            raise HTTPException(status_code=403, detail="MNEMO_TOKEN 未配置，仅允许本机访问")
        token = ""
        authz = request.headers.get("authorization", "")
        if authz.lower().startswith("bearer "):
            token = authz[7:].strip()
        token = token or request.headers.get("x-mnemo-token", "") or request.query_params.get("token", "")
        if token and token in _EXTRA_TOKENS:
            # 专属令牌：认人但不降权，名字留给后面的记账用
            try:
                request.state.mnemo_client = _EXTRA_TOKENS[token]
            except Exception:
                pass
            return
        if not token or not hmac.compare_digest(token, settings.token):
            # 2026-12-06（T-247）：客户端报「认证失败」时，光看 401 猜不出来是令牌错、
            # 还是把 "Bearer " 一起粘进了令牌框（那样会变成 Bearer Bearer ...）。
            # 只记长度、前 4 位和请求头长什么样，整串令牌绝不落日志。
            try:
                log.warning("mcp-auth-fail len=%d head=%r authz_head=%r xmnemo=%r ua=%r path=%s",
                            len(token), token[:4], authz[:16],
                            (request.headers.get("x-mnemo-token") or "")[:4],
                            (request.headers.get("user-agent") or "-")[:40],
                            request.url.path)
            except Exception:
                pass
            raise HTTPException(status_code=401, detail="令牌不对（invalid token）：请求头要带 Authorization: Bearer <令牌>。令牌在库的面板首页能看到，忘了就重启时重新设一个。")

    # ------------------------------------------------ 分区令牌（2026-11-25）
    # 给外部程序（persona 等）发一枚只能读写某个 scope 的凭证：越界 scope 一律 403，
    # 删除 / 改库 / 导出 / 策略 / gc 等管理接口仍然只认主令牌。
    # 文件默认与库同目录的 acl_tokens.json：
    #   {"tokens":[{"token":"...","name":"persona","scope":"persona","read":true,"write":true,"note":"..."}]}
    _acl_path = os.environ.get("MNEMO_ACL_FILE") or str(Path(settings.db_path).parent / "acl_tokens.json")
    _acl_state: dict[str, Any] = {"mtime": None, "tokens": []}

    def _acl_tokens() -> list[dict[str, Any]]:
        try:
            mtime = os.stat(_acl_path).st_mtime
        except OSError:
            return []
        if mtime != _acl_state.get("mtime"):
            try:
                with open(_acl_path, "r", encoding="utf-8") as f:
                    data = json.load(f) or {}
                _acl_state["tokens"] = [t for t in (data.get("tokens") or []) if t.get("token")]
                _acl_state["mtime"] = mtime
            except Exception:
                log.exception("acl file load failed: %s", _acl_path)
                return list(_acl_state.get("tokens") or [])
        return list(_acl_state.get("tokens") or [])

    def _bearer(request: Request) -> str:
        authz = request.headers.get("authorization", "")
        token = authz[7:].strip() if authz.lower().startswith("bearer ") else ""
        return token or request.headers.get("x-mnemo-token", "") or request.query_params.get("token", "")

    def scoped(request: Request) -> dict[str, Any]:
        """主令牌＝全权；acl_tokens.json 里的＝只该 scope 读/写；其余一律 401。"""
        token = _bearer(request)
        if settings.auth_required and settings.token and token and hmac.compare_digest(token, settings.token):
            return {"full": True, "name": "full", "scope": "", "talker": "",
                    "read": True, "write": True}
        for ent in _acl_tokens():
            if token and hmac.compare_digest(str(ent.get("token")), token):
                # 2026-12-08：acl 里标了 "full": true 的令牌＝全权（等同主令牌），
                # 但可以单独吊销、单独换，专门给 MCP 客户端用。
                # 老的分区令牌（不带 full 字段）行为一字未变。
                if ent.get("full"):
                    return {"full": True, "name": str(ent.get("name") or "full-acl"),
                            "scope": "", "talker": str(ent.get("talker") or ""),
                            "read": True, "write": True}
                return {"full": False, "name": str(ent.get("name") or "scoped"),
                        "scope": str(ent.get("scope") or ""),
                        "talker": str(ent.get("talker") or ""),   # 绑定对象（谁的白板）
                        "read": bool(ent.get("read", True)),
                        "write": bool(ent.get("write", False))}
        auth(request)                      # 原来的门禁：401 / 403
        return {"full": True, "name": "local", "scope": "", "talker": "",
                "read": True, "write": True}

    def guard_read(info: dict[str, Any], scope: str | None) -> str | None:
        """分区令牌只能读自己的 scope；请求里指定别的 scope 直接 403。"""
        if info["full"]:
            return scope
        if not info["read"] or not info["scope"]:
            raise HTTPException(403, "scope token: read not allowed")
        if scope and scope not in ("", "default") and scope != info["scope"]:
            raise HTTPException(403, f"scope token 只允许 scope={info['scope']}")
        return info["scope"]

    def guard_write(info: dict[str, Any], scope: str) -> str:
        """分区令牌只能写自己的 scope；显式写别的 scope 直接 403。"""
        if info["full"]:
            return scope
        if not info["write"] or not info["scope"]:
            raise HTTPException(403, "scope token: write not allowed")
        if scope and scope not in ("", "default") and scope != info["scope"]:
            raise HTTPException(403, f"scope token 只允许写 scope={info['scope']}")
        return info["scope"]

    def guard_talker(info: dict[str, Any], talker: str | None,
                     all_talkers: bool) -> tuple[str | None, bool]:
        """令牌绑了对象（acl 里的 talker 字段）就只能看这一份白板（2026-11-27 #13）。

        archive / search / window / read 这些接口都能传 all=true 跨对象读。
        以前只靠调用方自觉按 talker 过滤，持令牌的人传 all=true 就能把别人的原话
        全捞走。现在改成服务端硬拦：绑定过的令牌，请求里的 talker 被覆盖、
        all=true 直接失效。
        没绑 talker 的令牌（主令牌、现役 persona 令牌）行为完全不变，不会影响现网。
        写侧（plan_add 等）暂未纳入，等真有家人独立令牌时一并处理。
        """
        bound = str(info.get("talker") or "").strip()
        if bound:
            return bound, False
        return talker, all_talkers

    def bind_talker(info: dict[str, Any], talker: str | None) -> str | None:
        """写侧：令牌绑了对象就只能往这一份里写（2026-11-27 #16）。

        读侧靠 guard_talker 拦，写侧原来没管——持令牌的人传别人的 talker 就能
        往别人档里塞东西，比读更危险（能伪造"她说过"）。这里同样覆盖。
        """
        bound = str(info.get("talker") or "").strip()
        if bound:
            return bound
        return talker

    def too_long_warn(content: str, kind: str | None) -> dict[str, Any]:
        """长文提醒（2026-11-25）：非文档类 > 2000 字，十有八九是一堆事堆成一条，提示拆分。"""
        if (kind or "") in ("doc", "doc_chunk"):
            return {}
        if len(content or "") > 2000:
            return {"warn": "too-long: 正文超过 2000 字。一条只写一件事，长文会稀释向量、检索对不上"}
        return {}

    # ---------------------------------------------------------------- 客户端身份 / 限速
    # P0-①：写入必须能追到是谁写的。身份来自 X-Mnemo-Client 头，落到 source/actor，
    # 否则所有端都叫 "http"，出了问题无法溯源。strict=False 时未知身份只降级不拒绝，
    # 保证老客户端平滑过渡；确认四端都改了请求头后再把 strict 打开。
    _rate_buckets: dict[str, tuple[float, float]] = {}
    _rate_lock = threading.Lock()
    # 2026-12-07（T-314）：检索并发闸。实测这台 NAS（四核低功耗 J3455）单发检索
    # 0.59 秒、8 并发涨到 3.1 秒、40 并发要 22 秒且整机 load 冲到 15——CPU 就这么多，
    # 堆再多的线程只会互相抢，谁都慢。所以同时只放 6 个人进来算（8 并发实测 3.1 秒，
    # 6 个大约 2.3 秒，塞得进 persona 的 4 秒预算），其余在门口等；
    # 等超过 MNEMO_SEARCH_WAIT_S（默认 4 秒）就直接回 503，让 persona 那边
    # 按"取不到记忆"处理（它有熔断，读不到也照常回话），别让它干等到 4 秒预算用完。
    # 第一版定的是 3 个 / 1.5 秒，复核发现一句回话本身就会并发发好几路取材，
    # 3 个会把自家人的请求挡在外面，所以放宽到 6。
    # T-429 P3-1（2026-12-09）：burst 闸门要求「检索掉队 0 次」，6 个/2 秒在 30 路并喷
    # 必然有 503 掉队（实测 0–8 次）。试 10 个 / 4 秒：burst 两次 0 掉队、内存 272MiB/1GiB、
    # 单人延迟 p50 338–346 · p90 429–431（比 343/436–439 还略好），故默认改 10/4.0。
    # 仍可用 MNEMO_SEARCH_CONC / MNEMO_SEARCH_WAIT_S 覆盖。
    try:
        _SEARCH_CONC = max(1, int(os.environ.get("MNEMO_SEARCH_CONC", "10") or 10))
    except Exception:                        # noqa: BLE001
        _SEARCH_CONC = 10
    try:
        _SEARCH_WAIT_S = max(0.0, float(os.environ.get("MNEMO_SEARCH_WAIT_S", "4.0") or 4.0))
    except Exception:                        # noqa: BLE001
        _SEARCH_WAIT_S = 4.0
    _search_gate = threading.BoundedSemaphore(_SEARCH_CONC)
    # 检索体检（T-315）：把"卡不卡"用数字记下来，日报直接读，不用再翻日志。
    # 只留最近 200 次的耗时算分位，累计计数从本次启动开始算（重启清零）。
    _lat_lock = threading.Lock()
    _lat_recent: list[float] = []
    _lat_stat = {"n": 0, "busy": 0, "sum_ms": 0.0, "max_ms": 0.0, "slow": 0}

    def _lat_snapshot() -> dict[str, Any]:
        with _lat_lock:
            n = _lat_stat["n"]
            recent = sorted(_lat_recent)
            def _q(p: float) -> float:
                if not recent:
                    return 0.0
                i = min(len(recent) - 1, int(round((len(recent) - 1) * p)))
                return round(recent[i], 1)
            return {
                "calls": n,
                "busy": _lat_stat["busy"],
                "slow": _lat_stat["slow"],
                "avg_ms": round(_lat_stat["sum_ms"] / n, 1) if n else 0.0,
                "p50_ms": _q(0.5),
                "p95_ms": _q(0.95),
                "max_ms": round(_lat_stat["max_ms"], 1),
                "conc": _SEARCH_CONC,
            }
    _allow = {x.strip().lower() for x in (settings.client_allowlist or "").split(",") if x.strip()}
    # 2026-12-03 加：来源地址 → 端名。主人自己的机器 IP 固定，认得出就别再拼 unknown-net-*。
    _ip_map: dict[str, str] = {}
    for _pair in (settings.client_ip_map or "").split(","):
        _k, _, _v = _pair.partition("=")
        if _k.strip() and _v.strip():
            _ip_map[_k.strip()] = _v.strip().lower()

    def _src_host(request: Request) -> str:
        host = (request.client.host if getattr(request, "client", None) else "") or ""
        return host.strip()

    # 2026-12-05（总管令 P2：端名归一）：同一台机器上不同 MCP 客户端各报各的名字
    # （kimi-code / executor-mcp / dsh-mcp-client / mcp / full / unspecified），
    # 结果「哪个端在查记忆库」查不清。这里只做「能指认到某个端」的归并；
    # 认不出的留在 unknown-* 里 —— 宁可不知道，也不认错人。
    # 映射表另外落库一条（tags 含「端名表」），逐项标了证据/猜测，便于审计。
    _CLIENT_ALIAS = {
        "trae-cn": "trae",              # 证据：Trae CN 客户端自报名
        "trae_cn": "trae",
        "dsh-mcp-client": "dsh",        # 证据：名字即 DSH 侧 MCP 客户端
        "dsh_mcp_client": "dsh",
        "mcp": "unknown-mcp",           # 猜测：客户端没报 clientInfo 时的占位值
        "unspecified": "unknown-mcp",   # 证据：MCP 规范占位值，不指向任何端
        "full": "unknown-inject",       # 证据：inject 历史把模式名当端名传的脏值
        # kimi-code / executor-mcp 保留原名：归属未证实，不许瞎并（见库内端名表）
    }
    _GENERIC_TOKEN = {"full", "master", "root", "admin", "default", "all", "local"}

    # 2026-12-06（T-238）：有些客户端走 MCP 时既不报 clientInfo.name、也不带
    # x-mnemo-client 头，trace 里只能记成 "mcp"，分不清是 CodeBuddy 还是 AutoClaw。
    # 这里按浏览器标识里的品牌串兜底认人：只认明确的牌子，认不出就照旧记 unknown，
    # 宁可不知道，也不认错人。
    _UA_HINTS = (
        ("autoclaw", "autoclaw"), ("codebuddy", "codebuddy"), ("workbuddy", "workbuddy"),
        ("qianwen", "qianwen"), ("qwen", "qianwen"), ("trae", "trae"),
        ("kimi", "kimi"), ("doubao", "doubao"), ("minimax", "minimax"),
        ("mavis", "mavis"), ("cursor", "cursor"), ("claudecode", "claude-code"),
    )

    def _ua_client(ua: str) -> str:
        u = (ua or "").lower()
        for key, name in _UA_HINTS:
            if key in u:
                return name
        return ""

    def _alias(name: str) -> str:
        n = (name or "").strip().lower()
        return _CLIENT_ALIAS.get(n, n)

    # 2026-12-06（T-252）：端名合法性。有的写入端把整段话或 Windows 路径当 source 传来，
    # 「谁在写」报表里就冒出一条长句，看着像端名其实不是（库里已积 7 条）。
    # 只放行短、干净、像名字的东西；不合格一律回退到调用方给的兜底名。
    _SRC_MAX = 24
    _SRC_BAD = set("。！？；，、：（）「」『』《》\n\r\t")

    def _clean_source(v: Any, fallback: str = "") -> str:
        s = " ".join(str(v or "").split())
        if not s:
            return fallback
        if len(s) > _SRC_MAX or any(ch in _SRC_BAD for ch in s):
            log.info("端名不合格（长度 %d）：%.40s…，回退为 %s", len(s), s, fallback or "(空)")
            return fallback
        return s

    def _client_for(request: Request, info: dict[str, Any] | None = None) -> str:
        """端名取值顺序：请求头 > 令牌名（"full" 这类是令牌名不是端名，跳过）> 地址/UA 兜底。"""
        h = _alias(request.headers.get("x-mnemo-client") or "")
        _is_test = bool(request.headers.get("x-mnemo-test"))
        def _tag(n: str) -> str:
            return ("test:" + n) if (_is_test and not n.startswith("test:")) else n
        if h:
            return _tag(h)
        tn = str(((info or {}).get("name") or "")).strip().lower()
        if tn and tn not in _GENERIC_TOKEN:
            return _tag(tn)
        return client_of(request)   # 这一支里面已经带 tag，不重复加

    def client_of(request: Request) -> str:
        """2026-12-06：外面包一层，带 x-mnemo-test 头的请求端名前置 test:。
        病灶：靠 client 名判「是不是测试」永远判不准（unknown-local 108 条、
        unspecified 87 条看着像真人，按 query 内容一看全是我自己跑的）。
        头比名字硬，脚本随便改名也绕不过去。
        """
        name = _client_of_raw(request)
        if request.headers.get("x-mnemo-test") and not name.startswith("test:"):
            name = "test:" + name
        return name

    def _client_of_raw(request: Request) -> str:
        name = _alias(request.headers.get("x-mnemo-client") or "")
        if not name:
            # T-248：专属钥匙直接认人（比地址和浏览器标识都硬）
            _tk = getattr(getattr(request, "state", None), "mnemo_client", "") or ""
            if _tk:
                return _alias(_tk)
            # 2026-12-06（T-246）：只读门（7790）转来的请求，门那边用只读钥匙、
            # 不向本条链路上报身份，但会带一个纯标签头 x-mnemo-via（AutoClaw 这类端
            # 就是从这里露出名字的）。它只用来记账，不参与任何权限判定。
            _via = _alias(request.headers.get("x-mnemo-via") or "")
            if _via and _via not in ("mcp", "unknown-mcp"):
                return _via
            # 2026-12-03：没报身份的请求不再一律记 "unknown"，三级兜底：
            #   ⓪ 来源地址在 client_ip_map 里 → 直接认成对应端名（最准，优先）；
            #   ① User-Agent 认出是什么工具；
            #   ② 来源地址分出是哪台机器（本机脚本 / NAS 容器网段 / PC）。
            # 拼成 unknown-<地址段>[-工具]，至少能回答"这条是谁写的"。
            # 仍是 unknown-* 前缀，限流判断跟着 startswith 走，行为不变。
            mapped = _ip_map.get(_src_host(request).replace("::ffff:", ""))
            if mapped:
                return _alias(mapped)
            ua = (request.headers.get("user-agent") or "").lower()
            hint = ""
            for tag, h in (("workbuddy", "wbuddy"), ("trae", "trae"), ("qianwen", "qwen"),
                           ("python", "py"), ("curl", "curl"), ("okhttp", "okhttp"),
                           ("node", "node"), ("go-http", "go"), ("openai", "oai")):
                if tag in ua:
                    hint = h
                    break
            host = _src_host(request)
            clean = host.replace("::ffff:", "")
            if clean in ("", "::1", "127.0.0.1", "localhost"):
                zone = "local" if clean else "noip"
            else:
                zone = "net-" + clean.replace(".", "-").replace(":", "-")
            return f"unknown-{zone}" + (f"-{hint}" if hint else "")
        if settings.client_strict and name not in _allow:
            raise HTTPException(status_code=403, detail=f"unknown client: {name}")
        return name

    def client_ip_of(request: Request) -> str:
        """来源地址单独落 meta.client_ip，事后核对是谁写的用（2026-12-03）。"""
        return _src_host(request)

    def throttle(name: str) -> None:
        """P0-④：单客户端令牌桶，防止某个端的循环把库写爆。"""
        rps = settings.write_rate_per_sec
        if rps <= 0 or name.startswith("unknown"):
            return
        now = time.monotonic()
        with _rate_lock:
            tokens, last = _rate_buckets.get(name, (float(rps), now))
            tokens = min(float(rps), tokens + (now - last) * rps)
            if tokens < 1.0:
                raise HTTPException(status_code=429, detail=f"{name} 写入过快，请稍后重试")
            _rate_buckets[name] = (tokens - 1.0, now)

    # ---------------------------------------------------------------- 首页 / 健康
    @app.get("/", response_class=HTMLResponse)
    def root() -> str:
        """进站首页＝星图（2026-12-12 决定：主人要的是"3D 星图当门面"）。

        原来的文字版首页没删，挪到 /start：给排障用（一眼看条数、向量后端、接口清单），
        也给 star.html 万一缺失时当兜底。
        """
        try:
            return _STAR_FILE.read_text(encoding="utf-8")
        except FileNotFoundError:
            return index()

    @app.get("/start", response_class=HTMLResponse)
    def index() -> str:
        stats = st.stats()
        tools = "".join(f"<li><code>{t['name']}</code> — {t['description']}</li>" for t in TOOLS)
        return f"""<!doctype html><meta charset="utf-8"><title>mnemo</title>
<style>body{{font:14px/1.7 -apple-system,Segoe UI,Roboto,sans-serif;max-width:860px;margin:40px auto;padding:0 18px;color:#222}}
h1{{font-size:22px}}code{{background:#f4f4f5;padding:1px 5px;border-radius:4px}}li{{margin:4px 0}}.k{{color:#666}}</style>
<h1>mnemo · 自托管长期记忆库</h1>
<p style="margin:14px 0 22px"><a href="/" style="display:inline-block;padding:10px 18px;border-radius:10px;background:#111827;color:#fff;text-decoration:none">→ 进入星图（3D，现在就是首页）</a>
<a href="/panel" style="margin-left:10px">管理面板</a></p>
<p class="k">单文件 SQLite（本地数据库文件）真源 · 向量+全文+图关联混合检索 · 自动遗忘 · 自我升级 · MCP（模型接入协议）/ REST（普通网页接口）双协议</p>
<p>当前：<b>{sum(stats['counts'].values())} 条记忆</b> / {sum(stats['edges'].values())} 条关联边 /
向量后端（检索插件） <code>{stats['vector_backend']}</code> / 模型（中文向量模型） <code>{stats['embed_model']}</code> / 模式 <code>{stats['embed_quality']}</code></p>
<h2>管理面板</h2>
<p><a href="/panel">打开管理面板（/panel）</a> — 图形化管理：浏览 / 检索 / 编辑 / 联想 / 遗忘 / 巩固 / 策略。</p>
<p><a href="/bench/">题库：测你自己的库、看别人跑出来多少（/bench/）</a> — 118 条语料、74 道题，点几下出分。</p>
<p><a href="/help">中文接口说明书（/help）</a> — 每条接口干嘛、要填什么，页面上能直接点“发送试试”。</p>
<h2>REST 接口（网页直接调用）</h2>
<ul><li><code>POST /v1/memories</code> 写入</li><li><code>POST /v1/search</code> 混合检索</li>
<li><code>POST /v1/associate</code> 联想</li><li><code>POST /v1/grow</code> 自我升级</li>
<li><code>POST /v1/gc</code> 自动遗忘分级</li><li><code>GET /v1/stats</code> 状态</li>
<li>接口文档 <code>/docs</code>（英文调试台，按钮含义：Authorize＝填令牌、Try it out＝试一试、Execute＝执行、Schemas＝数据结构）</li></ul>
<h2>MCP 工具（模型接入协议，地址 POST /mcp）</h2><ul>{tools}</ul>
<p class="k">鉴权（带令牌才能调用）：请求头里写 <code>Authorization: Bearer &lt;MNEMO_TOKEN&gt;</code>，或简写 <code>X-Mnemo-Token</code>（两种写法二选一，令牌就是部署时写在 <code>.env</code> 里的 MNEMO_TOKEN）</p>"""

    @app.get("/help", response_class=HTMLResponse)
    def help_page() -> str:
        """中文接口说明书（每条接口怎么填、能直接试）。"""
        try:
            return _HELP_FILE.read_text(encoding="utf-8")
        except OSError:
            return "<meta charset=utf-8><p>说明书文件 help.html 不在，先把它放回程序目录。</p>"

    @app.get("/who", response_class=HTMLResponse)
    def who_page() -> str:
        """谁在用记忆库（按端看检索留痕，中文页）。"""
        try:
            return _WHO_FILE.read_text(encoding="utf-8")
        except OSError:
            return "<meta charset=utf-8><p>页面文件 who.html 不在，先把它放回程序目录。</p>"

    @app.get("/panel", response_class=HTMLResponse)
    def panel() -> str:
        """管理面板（静态单页，数据接口仍走 /v1，需要 Bearer Token）。"""
        try:
            return _PANEL_FILE.read_text(encoding="utf-8")
        except FileNotFoundError:
            raise HTTPException(status_code=500, detail="panel.html 缺失")

    @app.get("/star", response_class=HTMLResponse)
    def star_page() -> str:
        """3D 星图（进站首页）。页面与 lib/ 里的 three.js 都是原样带过来的单页，
        数据只打 /v1/panel/graph（只读、走 auth），页面自己不写库。"""
        try:
            return _STAR_FILE.read_text(encoding="utf-8")
        except FileNotFoundError:
            raise HTTPException(status_code=500, detail="star.html 缺失")

    # ---------------------------------------------------------------- 题库（只读静态，21cy）
    # 题库是三个单文件网页 + 题目语料（v2/）+ 实测结果（results/），放在 mnemo/bench_site/。
    # 只读、不碰库、不需要令牌：它自己拿 /v1 去问（问的时候页面里填地址与令牌）。
    _BENCH_SITE = Path(__file__).resolve().parent / "bench_site"

    def _bench_resolve(rest: str) -> Path:
        base = _BENCH_SITE.resolve()
        p = (base / (rest or "index.html")).resolve()
        if p != base and base not in p.parents:
            raise HTTPException(status_code=400, detail="路径不合法")
        if p.is_dir():
            p = p / "index.html"
        if not p.exists() or not p.is_file():
            raise HTTPException(status_code=404, detail="题库里没有这个文件")
        return p

    def _bench_media(name: str) -> str:
        low = name.lower()
        if low.endswith(".html"):
            return "text/html; charset=utf-8"
        if low.endswith(".json"):
            return "application/json"
        if low.endswith(".jsonl") or low.endswith(".txt") or low.endswith(".md"):
            return "text/plain; charset=utf-8"
        if low.endswith(".png"):
            return "image/png"
        return "application/octet-stream"

    @app.get("/bench", response_class=HTMLResponse)
    def bench_fix_slash() -> str:
        """题库首页固定带尾斜杠：否则页内相对链接会跑到站点根上去。"""
        return ('<meta charset="utf-8"><title>题库</title>'
                '<meta http-equiv="refresh" content="0;url=/bench/">'
                '<p style="font:15px/1.7 -apple-system,Segoe UI,sans-serif;padding:26px">'
                '正在打开题库…<a href="/bench/">点这里继续</a></p>')

    @app.get("/bench/", response_class=HTMLResponse)
    def bench_home() -> FileResponse:
        p = _bench_resolve("index.html")
        return FileResponse(str(p), media_type="text/html; charset=utf-8")

    @app.get("/bench/{rest:path}")
    def bench_file(rest: str) -> FileResponse:
        p = _bench_resolve(rest)
        return FileResponse(str(p), media_type=_bench_media(p.name))
    @app.get("/lib/{name}")
    def star_lib(name: str) -> FileResponse:
        """星图用的两个第三方脚本。名字必须命中白名单，否则 404。"""
        if name not in _STAR_LIB_ALLOW:
            raise HTTPException(status_code=404, detail="not found")
        path = _STAR_FILE.with_name("lib") / name
        if not path.exists():
            raise HTTPException(status_code=404, detail=f"{name} 缺失")
        return FileResponse(path, media_type="application/javascript")

    # ---------------------------------------------------------------- 模型配置（S21，读写）
    # 这一组是**唯一可以从网页改配置**的入口，所以每个都要 auth、都要把"改了什么"
    # 写进日志。设计见 mnemo/modelops.py 顶部：语言模型是"换三个字符串"，向量模型是
    # "删表重建"，两者风险差三个数量级，端点也分开，绝不合并成一个 save。
    @app.get("/v1/model/config", dependencies=[Depends(auth)])
    def model_config() -> dict[str, Any]:
        return {
            "llm": _model.llm_config(settings.data_dir, settings),
            "presets": _model.PRESETS,
            "data_dir": str(settings.data_dir),
        }

    @app.post("/v1/model/test", dependencies=[Depends(auth)])
    def model_test(body: "ModelTestBody") -> dict[str, Any]:
        res = _model.test_chat(body.base, body.key or "", body.model, timeout=body.timeout_s)
        if res.get("ok"):
            log.info("模型连通测试通过：%s → %s（%s ms）", body.base, res.get("model"), res.get("latency_ms"))
        else:
            log.warning("模型连通测试失败：%s → %s", body.base, res.get("error"))
        return res

    @app.get("/v1/model/models", dependencies=[Depends(auth)])
    def model_list(base: str = "", key: str = "") -> dict[str, Any]:
        return _model.list_models(base or str(settings.llm_url or ""), key or str(settings.llm_key or ""))

    @app.put("/v1/model/llm", dependencies=[Depends(auth)])
    def model_llm(body: "ModelSaveBody") -> dict[str, Any]:
        """保存并立即生效（不重启）。key 不传＝不动原密钥，传空串＝清空。"""
        try:
            res = _model.save_llm(settings.data_dir, settings,
                                  base=body.base, model=body.model, key=body.key, note=body.note or "")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        log.warning("面板改语言模型：%s model=%s（此操作立刻影响分诊/判重/摘要/提炼）", body.base, body.model)
        return res

    @app.post("/v1/model/off", dependencies=[Depends(auth)])
    def model_off(on: bool = True) -> dict[str, Any]:
        log.warning("面板切语言模型总闸：%s", "关" if on else "开")
        return _model.set_off(settings.data_dir, settings, on)

    @app.get("/v1/model/embed", dependencies=[Depends(auth)])
    def model_embed_info() -> dict[str, Any]:
        info = _model.embed_info(st, settings)
        cands = _model.scan_models(settings.model_dir, [str(getattr(settings, "embed_dir", "") or "")])
        for c in cands:
            c["is_current"] = c["dim"] == info["dim"] and c["dir"] == info["model_dir"]
        info["candidates"] = cands
        return info

    @app.post("/v1/model/embed/switch", dependencies=[Depends(auth)])
    def model_embed_switch(body: "ModelEmbedBody") -> dict[str, Any]:
        """换向量模型。

        三种走法：本地 onnx（dir 指向模型目录）、降级演练（backend=hash）、
        线上 http（base/key/model + consent=同意外发）。后两者都要重建索引。
        """
        if body.backend == "http":
            try:
                res = _model.switch_http_embed(
                    settings.data_dir, st, base=body.base, key=body.key or "",
                    model=body.model, consent=body.consent)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
            except RuntimeError as exc:
                raise HTTPException(status_code=409, detail=str(exc))
            log.warning("面板开通线上向量模型：%s / %s（%d 维）—— 正文开始外发",
                        body.base, body.model, res["new"]["dim"])
            return res
        if (body.confirm or "").strip() != "确认换模型":
            raise HTTPException(status_code=400, detail="换向量模型会重建索引，请求里必须带 confirm=确认换模型")
        try:
            res = _model.switch_embed(settings.data_dir, st, body.dir, backend=body.backend, dim=body.dim)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        log.warning("面板换了向量模型：%s dim=%d（后台重建已启动）", res["new"]["name"], res["new"]["dim"])
        return res

    @app.post("/v1/model/embed/http/test", dependencies=[Depends(auth)])
    def model_embed_http_test(body: "ModelEmbedBody") -> dict[str, Any]:
        """只探一条，确认能连、拿维度。不碰库里任何真实记忆。"""
        res = _model.probe_http_embed(body.base, body.key or "", body.model)
        log.info("线上向量模型探测：%s → %s", body.base, res)
        return res

    @app.get("/v1/model/embed/job", dependencies=[Depends(auth)])
    def model_embed_job() -> dict[str, Any]:
        return _model.job_state()

    # ---------------------------------------------------------------- 面板聚合（只读）
    @app.get("/v1/panel/{part}", dependencies=[Depends(auth)])
    def panel_agg(part: str, limit: int = 160, hours: int = 48, days: int = 0) -> dict[str, Any]:
        """给面板用的统计接口：图谱 / 运营榜 / 写入时间线。

        只读打开 SQLite（mode=ro），与 REST 写路径互不干扰；NAS Web 版对应 agg.php。

        days（2026-12-12 / S22-遗留 3）：星图页底部的"时间窗"滑块一直在传这个参数，
        但这个接口以前不认，于是"拖动没反应"。现在真的按 created_at 过滤，
        并把 span_days/days 回给页面，滑块的位置和刻度才跟数据对得上。
        """
        con = sqlite3.connect(f"file:{settings.db_path}?mode=ro", uri=True, timeout=6)
        con.row_factory = sqlite3.Row
        try:
            if part == "graph":
                lim = max(30, min(400, int(limit)))
                where = "state IN ('active','cold') AND superseded_by IS NULL"
                args: list[Any] = []
                d = max(0, min(3650, int(days or 0)))
                if d:
                    where += " AND created_at >= datetime('now', ?)"
                    args.append(f"-{d} days")
                rows = con.execute(
                    "SELECT id,title,substr(content,1,80) AS content,kind,scope,importance,state,"
                    "access_count,pinned,created_at,updated_at FROM memory "
                    "WHERE " + where + " ORDER BY pinned DESC, importance DESC, access_count DESC LIMIT ?",
                    (*args, lim),
                ).fetchall()
                ids = {r["id"] for r in rows}
                deg: dict[str, int] = {}
                for r in con.execute(
                    "SELECT source_id AS id, count(*) AS c FROM edge WHERE invalidated_at IS NULL GROUP BY source_id"
                ):
                    deg[r["id"]] = deg.get(r["id"], 0) + int(r["c"])
                for r in con.execute(
                    "SELECT target_id AS id, count(*) AS c FROM edge WHERE invalidated_at IS NULL GROUP BY target_id"
                ):
                    deg[r["id"]] = deg.get(r["id"], 0) + int(r["c"])
                edges: list[dict[str, Any]] = []
                for e in con.execute(
                    "SELECT source_id,target_id,relation,weight FROM edge "
                    "WHERE invalidated_at IS NULL AND weight >= 0.35 ORDER BY weight DESC LIMIT 6000"
                ):
                    if e["source_id"] not in ids or e["target_id"] not in ids:
                        continue
                    edges.append({
                        "s": e["source_id"], "t": e["target_id"],
                        "rel": e["relation"], "w": round(float(e["weight"]), 3),
                    })
                    if len(edges) >= 1400:
                        break
                nodes = [{
                    "id": r["id"],
                    "title": r["title"] or (r["content"] or "")[:24],
                    "kind": r["kind"],
                    "scope": r["scope"],
                    "importance": round(float(r["importance"] or 0), 3),
                    "state": r["state"],
                    "degree": deg.get(r["id"], 0),
                    "pinned": int(r["pinned"] or 0),
                    # 星图按 created_at 算"这条几岁了"，没有这两个字段滑块就没法工作
                    "created_at": r["created_at"],
                    "updated_at": r["updated_at"],
                } for r in rows]
                span = 0
                try:
                    # 用 SQLite 自己算：库里 created_at 有带 T 和不带 T 两种写法，
                    # 在 Python 里 strptime 两遍很容易漏一种，julianday 两种都认。
                    row = con.execute(
                        "SELECT CAST(julianday('now') - julianday(MIN(created_at)) AS INTEGER) AS d "
                        "FROM memory WHERE state != 'deleted'"
                    ).fetchone()
                    span = max(0, int(row["d"] or 0)) if row else 0
                except Exception:
                    span = 0
                return {"nodes": nodes, "edges": edges,
                        "meta": {"span_days": span, "days": d, "total": len(nodes)}}

            if part == "timeline":
                rows = con.execute(
                    "SELECT substr(created_at,1,10) AS d, count(*) AS n FROM memory "
                    "WHERE state != 'deleted' GROUP BY d ORDER BY d DESC LIMIT 60"
                ).fetchall()
                return {"days": [{"d": r["d"], "n": int(r["n"])} for r in reversed(rows)]}

            if part == "ops":
                ent: dict[str, int] = {}
                tag: dict[str, int] = {}

                def _jlist(raw: Any) -> list[Any]:
                    try:
                        v = json.loads(raw) if raw else []
                    except (TypeError, ValueError):
                        return []
                    return v if isinstance(v, list) else []

                for r in con.execute("SELECT entities, tags FROM memory WHERE state != 'deleted'"):
                    for e in _jlist(r["entities"]):
                        k = str(e).strip()
                        if (2 <= len(k) <= 24 and not re.fullmatch(r"\d+", k)
                                and "\n" not in k and ":" not in k and "/" not in k and "\\" not in k):
                            ent[k] = ent.get(k, 0) + 1
                    for t in _jlist(r["tags"]):
                        k = str(t).strip()
                        if k and len(k) <= 20 and not re.fullmatch(r"\d+", k):
                            tag[k] = tag.get(k, 0) + 1
                top_ent = [{"name": k, "count": v} for k, v in sorted(ent.items(), key=lambda x: -x[1])[:30]]
                top_tag = [{"name": k, "count": v} for k, v in sorted(tag.items(), key=lambda x: -x[1])[:30]]
                conflicts = [dict(r) for r in con.execute(
                    "SELECT e.source_id, e.target_id, e.relation, e.weight, e.created_at, "
                    "m1.title AS src_title, m2.title AS tgt_title FROM edge e "
                    "LEFT JOIN memory m1 ON m1.id = e.source_id "
                    "LEFT JOIN memory m2 ON m2.id = e.target_id "
                    "WHERE e.relation = 'conflict' AND e.invalidated_at IS NULL "
                    "ORDER BY e.weight DESC LIMIT 30"
                )]
                states = [{"state": r["state"], "n": int(r["n"])} for r in con.execute(
                    "SELECT state, count(*) AS n FROM memory GROUP BY state"
                )]
                return {"entities": top_ent, "tags": top_tag, "conflicts": conflicts, "states": states}
            if part == "quality":
                # 2026-12-06（T-253）：原来的「命中」只看 recall_trace.used_count，可客户端
                # 基本不回传 memory_feedback（今天 3,004 次检索只有 63 次带 used），
                # 拿它算命中率会把人看低十倍。这里改成不依赖客户端自觉的代理口径：
                # 条目被返回之后，有没有在之后又被打开过（last_access_at 晚于本次召回时间）。
                hrs2 = max(1, min(24 * 30, int(hours)))
                since2 = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - hrs2 * 3600))
                rows2 = con.execute(
                    "SELECT ts, client, item_ids, item_count, used_count FROM recall_trace "
                    "WHERE ts >= ? ORDER BY ts DESC LIMIT 600",
                    (since2,),
                ).fetchall()

                def _ids(raw: Any) -> list[str]:
                    try:
                        v = json.loads(raw) if raw else []
                    except (TypeError, ValueError):
                        return []
                    return [str(x) for x in v] if isinstance(v, list) else []

                trs = [(r["ts"], r["client"], _ids(r["item_ids"]),
                        int(r["item_count"] or 0), int(r["used_count"] or 0),
                        r["item_ids"]) for r in rows2]
                # 2026-12-10（S22）：脚手架客户端不计入总盘。
                # 起因：近 7 天 reopen_rate 0.499，看着像"半数召回被重开"；拆开发现 replay:dsh
                # 一家占了 1849 条被返回里的 910 条——它是回放测试客户端，同样的问句反复打，
                # 天然会把条目光重复捞。真实客户端 doubao-workbench 只有 0.051。这个数不分开，
                # 谁看都会读错。
                # 判定口径：前缀匹配而不是包含匹配，否则真的在用 dsh 会被 ^replay: 之外的
                # "replay" 子串误伤（反过来，也别把 dsh 当 replay:dsh 排掉）。
                _SCAFFOLD_PREFIX = ("replay:", "replay-", "eval", "probe", "s20-selfcheck")

                def _is_scaffold(cli: str) -> bool:
                    c = (cli or "").strip().lower()
                    if not c:
                        return True                      # 没带端名的内部调用，也不进总盘
                    if c.startswith(_SCAFFOLD_PREFIX):
                        return True
                    return bool(re.match(r"^s\d+[a-z]?-", c))   # 自测端：s22-rulefirst 这类

                allids: list[str] = []
                seen_ids: set[str] = set()
                for t in trs:
                    for mid in t[2]:
                        if mid not in seen_ids:
                            seen_ids.add(mid)
                            allids.append(mid)
                acc: dict[str, str] = {}
                for i in range(0, len(allids), 400):
                    chunk = allids[i:i + 400]
                    qq = "SELECT id, last_access_at FROM memory WHERE id IN (%s)" % ",".join("?" * len(chunk))
                    for r in con.execute(qq, chunk):
                        acc[r["id"]] = r["last_access_at"] or ""
                served = reopened = used = 0
                v_served = v_reopened = v_traces = 0
                sc_names: dict[str, int] = {}
                bc: dict[str, list[int]] = {}
                for ts, cli, ids, ic, uc, raw in trs:
                    b = bc.setdefault(cli, [0, 0, 0])
                    b[2] += 1
                    used += 1 if uc > 0 else 0
                    scaf = _is_scaffold(cli)
                    if scaf:
                        sc_names[cli] = sc_names.get(cli, 0) + 1
                    else:
                        v_traces += 1
                    for mid in ids:
                        served += 1
                        b[0] += 1
                        if not scaf:
                            v_served += 1
                        la = acc.get(mid, "")
                        # 严格大于：注入会在同一次请求里 touch，等于自己给自己记一次
                        if la and la > ts:
                            reopened += 1
                            b[1] += 1
                            if not scaf:
                                v_reopened += 1
                clients_q = [{"client": k, "served": v[0], "reopened": v[1], "traces": v[2],
                              "rate": round(v[1] / v[0], 3) if v[0] else 0.0,
                              "scaffold": _is_scaffold(k)}
                             for k, v in sorted(bc.items(), key=lambda x: -x[1][0])[:20]]
                return {
                    "hours": hrs2, "since": since2,
                    # 顶层数=有效客户端（不含脚手架），这是应该看的那个
                    "traces": v_traces, "served": v_served, "reopened": v_reopened,
                    "reopen_rate": round(v_reopened / v_served, 3) if v_served else 0.0,
                    "all": {"traces": len(trs), "served": served, "reopened": reopened,
                            "reopen_rate": round(reopened / served, 3) if served else 0.0},
                    "scaffold": {"traces": len(trs) - v_traces, "served": served - v_served,
                                 "clients": [{"client": k, "traces": v} for k, v in
                                             sorted(sc_names.items(), key=lambda x: -x[1])]},
                    "used_traces": used,
                    "used_rate": round(used / len(trs), 3) if trs else 0.0,
                    "note": "顶层 reopen_rate=有效客户端口径（已剔除 replay:/eval*/probe/s20-selfcheck 与自测端，"
                            "见 all / scaffold 两个分块）；reopen_rate 本身是复现率——条目被返回后又被后续检索捞到的比例，"
                            "含同一轮注入触碰，不依赖客户端回传，比 used_rate 可信；"
                            "used_rate=客户端主动回传 memory_feedback 的比例，普遍偏低，只作旁证",
                    "clients": clients_q,
                }
            if part == "who":
                # 2026-12-06（T-236）：谁在查记忆库。按端聚合 recall_trace，
                # 顺带给出最近的代表查询。写入侧 memory 表没有 client 列，
                # 所以只报「窗口内新增多少条」，不做假归属。
                hrs = max(1, min(24 * 90, int(hours)))
                since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - hrs * 3600))
                rows = con.execute(
                    "SELECT client, count(*) AS n, max(ts) AS last, sum(item_count) AS items "
                    "FROM recall_trace WHERE ts >= ? GROUP BY client ORDER BY n DESC LIMIT 40",
                    (since,),
                ).fetchall()
                clients = []
                for r in rows:
                    smp = con.execute(
                        "SELECT query, ts FROM recall_trace WHERE ts >= ? AND client = ? "
                        "ORDER BY ts DESC LIMIT 4",
                        (since, r["client"]),
                    ).fetchall()
                    clients.append({
                        "client": r["client"],
                        "n": int(r["n"]),
                        "last": r["last"],
                        "items": int(r["items"] or 0),
                        "samples": [{"q": (s["query"] or "")[:60], "ts": s["ts"]} for s in smp],
                    })
                # 写入侧 memory 表有 source 列（写入时没填就用端名兜底），
                # 所以「谁在写」可以按来源真算，不用猜。
                writers = [{"source": r["s"], "n": int(r["n"])} for r in con.execute(
                    "SELECT COALESCE(NULLIF(source,''),'(未填来源)') AS s, count(*) AS n FROM memory "
                    "WHERE created_at >= ? AND state != 'deleted' GROUP BY s ORDER BY n DESC LIMIT 15",
                    (since,),
                )]
                wrote = sum(w["n"] for w in writers)
                # 端名脏数据（T-252）直接标出来，免得报表里混进长句还看不出来
                dirty_w = [w for w in writers if len(w["source"]) > 24]
                return {"hours": hrs, "since": since, "clients": clients,
                        "writers": writers, "wrote": int(wrote),
                        "dirty_writers": dirty_w}

        finally:
            con.close()
        raise HTTPException(404, "unknown panel part")

    # 2026-12-10（S-1210 夜）：健康探针绝不许阻塞。
    # 复盘：压测时 /health 不响应、请求排队、重启就好了，可日志里没有 traceback、RestartCount=0、
    # OOMKilled=false —— 说明进程没崩，是**探针自己排在队尾**：容器只有 2 核（NanoCpus=2e9），
    # 实测 cgroup 已经常态节流（nr_throttled 7506/75449 ≈ 10% 的周期被限流，累计 868 秒），
    # 而这条探针每 60 秒来一次、超时 20 秒、连着 3 次失败就标 unhealthy。
    # 原来的 health() 过期时**在请求线程里**全库计数（0.3~1.2 秒，被 CPU 抢光时更久），
    # 于是"探活"这件事本身成了压测里最先喘不过气的那个。
    # 改法：缓存过期只起后台线程去刷，请求线程永远立刻返回上一次的值（附带新鲜度秒数）。
    # 想同步拿准数的是 /v1/stats，不是 /health —— 上线脚本也是用它判 vis.ok。
    _HEALTH_CACHE = {"t": 0.0, "counts": None, "busy": False, "profile_rows": None}

    def _refresh_health_counts() -> None:
        if _HEALTH_CACHE["busy"]:
            return
        _HEALTH_CACHE["busy"] = True
        try:
            _HEALTH_CACHE["counts"] = st.stats()["counts"]
            # 2026-12-11：档案表在当前有效行数。切 profile.extract=on 之后
            # 「表有没有真的涨」只能靠这个数一眼看出来，不然得进容器查库。
            try:
                _HEALTH_CACHE["profile_rows"] = st.db.q1(
                    "SELECT COUNT(*) AS n FROM profile WHERE COALESCE(valid_to,'')=''")["n"]
            except Exception as _pe:  # noqa: BLE001
                log.warning("health profile_rows refresh failed: %s", _pe)
            _HEALTH_CACHE["t"] = time.time()
        except Exception as exc:  # noqa: BLE001
            log.warning("health counts refresh failed: %s", exc)
        finally:
            _HEALTH_CACHE["busy"] = False

    @app.get("/health")
    def health() -> dict[str, Any]:
        _now = time.time()
        _age = _now - float(_HEALTH_CACHE["t"] or 0.0)
        if _HEALTH_CACHE["counts"] is None:
            # 只有进程刚起来、缓存还空这一次允许同步取；之后一律后台刷
            _refresh_health_counts()
            _age = 0.0
        elif _age > 10.0:
            threading.Thread(target=_refresh_health_counts, daemon=True).start()
        return {
            "ok": True,
            "ts": int(time.time()),
            "db": str(settings.db_path),
            "vector_backend": st.db.vec_backend,
            "embed": st.embedder.name,
            "embed_quality": st.embedder.quality,
            "counts": _HEALTH_CACHE["counts"],
            # 计数的新鲜度：正常 0~12 秒；明显变大说明后台刷新被卡住了（这才是真该看的信号）
            "counts_age_s": round(max(0.0, _age), 1),
            # 档案表当前有效行数（不含已关闭的历史行）。切抽取开关后看它涨不涨。
            "profile_rows": _HEALTH_CACHE["profile_rows"],
            # 检索体检：本次启动以来的调用数、忙拒数、慢调用数与耗时分位（毫秒）
            "search": _lat_snapshot(),
            # 事实抽取体检：ok/zero/fail 计数与最后一次成功/失败时间。
            # 这条管线曾静默停摆 8 天（开关被切 shadow + 超时全失败），扫一眼这里就能发现。
            "profile_extract": _profile.extract_stats(),
        }

    def _lossy_text(txt: str) -> str:
        """返回命中的编码破坏形态（空串=没问题）。"""
        if "???" in txt:
            return "连续问号（客户端把中文转成了 ?）"
        if "\ufffd" in txt:
            return "替换符 U+FFFD（解码时丢字节）"
        return ""

    def _guard_encoding(body, cid: str, request, kind: str) -> None:
        """写入前挡编码破坏：宁可 400 让人看见，也不让问号条静默进库。

        起因（2026-12-05）：多个 MCP 客户端写进来的中文全变成问号，库里
        content 十六进制是 5736203F3F3F3F3A…。客户端有损转换丢掉的字节
        服务端救不回来，只能在入口拦。
        """
        txt = "%s\n%s" % (body.title or "", body.content or "")
        why = _lossy_text(txt)
        if not why:
            return
        if (request.headers.get("x-allow-lossy") or "").strip().lower() in ("1", "true", "yes"):
            log.warning("编码破坏但被 x-allow-lossy 放行：client=%s why=%s", cid, why)
            return
        if kind in ("doc", "doc_chunk"):
            log.warning("编码破坏（文档类，仅记日志）：client=%s why=%s len=%d", cid, why, len(txt))
            return
        log.warning("编码破坏写入被拒：client=%s why=%s", cid, why)
        raise HTTPException(status_code=400, detail={
            "error": "lossy_encoding",
            "why": why,
            "client": cid,
            "fix": "请求体必须是 UTF-8 字节。PowerShell 用 [Text.Encoding]::UTF8.GetBytes($json)；"
                   "Python 用 json.dumps(obj, ensure_ascii=False).encode('utf-8')；"
                   "curl 用 --data-binary @file.json 且文件存 UTF-8。",
            "force": "确认内容确实该带问号/替换符时，加请求头 x-allow-lossy: 1",
        })

    # ---------------------------------------------------------------- 记忆
    @app.post("/v1/memories")
    def write(body: WriteBody, request: Request, info: dict[str, Any] = Depends(scoped)) -> dict[str, Any]:
        cid = client_of(request)
        throttle(cid)
        _guard_encoding(body, cid, request, body.kind)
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

    # ---------------------------------------------------------------- 检索 / 联想
    def _norm_stamp(s: str) -> str | None:
        """把常见的时间写法归一成 YYYY-MM-DDTHH:MM:SSZ（只按字面，不做时区换算）。

        2026-12-10（21z）：库里原来只有「写进来的时间」，没有「事情发生的时间」，
        而题库与真实使用都靠后者（半年前换的路由器、上周三改的密码）。
        """
        t = str(s or "").strip().replace("/", "-").replace("年", "-").replace("月", "-").replace("日", "")
        m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})(?:[T ](\d{1,2}):(\d{2})(?::(\d{2}))?)?", t)
        if not m:
            return None
        y, mo, d, hh, mi, se = m.groups()
        try:
            return "%04d-%02d-%02dT%02d:%02d:%02dZ" % (int(y), int(mo), int(d),
                                                       int(hh or 0), int(mi or 0), int(se or 0))
        except Exception:
            return None

    def _note_ignored(out: Any, request: Request, allowed: set, alias: dict) -> Any:
        """不认识的查询参数不再「当没听见」：原样告诉调用方哪几个被忽略、大概想用哪个。

        2026-12-10（21z）：体检时传 status=deleted 得到的是 4 条正常记忆 + 200，
        调用方以为自己筛成功了。这种事不能靠人记文档，得让回体自己说话。
        """
        if not isinstance(out, dict):
            return out
        got = [k for k in request.query_params.keys() if k not in allowed]
        if not got:
            return out
        out["ignored_params"] = got
        nice = [("%s（你想用的是 %s 吧）" % (k, alias[k])) if k in alias else k for k in got]
        out["hint"] = ("这些参数没生效、已被忽略：" + "、".join(nice) +
                       "。这个接口认的是 " + "、".join(sorted(allowed)) + "。")
        return out


    def _gated(fn):
        """过检索并发闸：拿不到名额就快速失败，不排队硬等；顺手记耗时体检。"""
        if not _search_gate.acquire(timeout=_SEARCH_WAIT_S):
            with _lat_lock:
                _lat_stat["busy"] += 1
            log.warning("search 排队超时（并发上限 %d，已等 %.1fs），直接回 503",
                        _SEARCH_CONC, _SEARCH_WAIT_S)
            raise HTTPException(503, "busy: 检索排队超时，稍后再试")
        t0 = time.time()
        try:
            return fn()
        finally:
            _search_gate.release()
            ms = (time.time() - t0) * 1000.0
            with _lat_lock:
                _lat_stat["n"] += 1
                _lat_stat["sum_ms"] += ms
                if ms > _lat_stat["max_ms"]:
                    _lat_stat["max_ms"] = ms
                if ms >= 1500.0:
                    _lat_stat["slow"] += 1
                _lat_recent.append(ms)
                if len(_lat_recent) > 200:
                    del _lat_recent[:len(_lat_recent) - 200]
            if ms >= 1500.0:
                log.warning("search 慢 %.0fms（并发上限 %d）", ms, _SEARCH_CONC)

    @app.post("/v1/search")
    def search(body: SearchBody, request: Request,
               info: dict[str, Any] = Depends(scoped)) -> dict[str, Any]:
        body.scope = guard_read(info, body.scope)
        return _gated(lambda: st.search(
            body.query, k=(body.limit or body.k), scope=body.scope, kinds=body.kinds,
            include_archived=body.include_archived, include_superseded=body.include_superseded,
            mode=body.mode, explain=body.explain, touch=body.touch,
            include_raw=body.include_raw, as_of=body.as_of,
            include_ext=body.include_ext,
            # 2026-12-04（W1-#072）：显式要了才落轨迹，见 SearchBody 里的说明
            trace=body.trace, client=(_alias(body.client) if body.client else client_of(request)),
            with_profile=True))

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
                                        include_ext=include_ext))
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
                   request: Request = None,  # type: ignore[assignment]
                   info: dict[str, Any] = Depends(scoped)) -> dict[str, Any]:
        ch, gp, ud = channel, group, uid
        if not info.get("full"):
            ch, gp, ud = "", "", ""
        # 2026-12-12：诊断用——x-mnemo-nocache: 1 跳过 45 秒注入缓存。
        # 起因是量注入时 A/B 同一问句、下一档回来仍在 TTL 内，读出上一档结果，
        # 把 n=5/chars=1500 和 n=3/chars=600 混成"逐字相同"，结论差点写反。
        # 只影响读缓存，不改任何检索/打分行为。
        _nocache = (request.headers.get("x-mnemo-nocache") or "").strip() not in ("", "0") \
            if request is not None else False
        _ck = _inject_cache_key("g", q, n, floor, chars, ch, gp, ud, mode, include_ext, text,
                                _client_for(request, info) if request is not None else "")
        if not _nocache:
            _hit = _inject_cache_get(_ck)
            if _hit is not None:
                out = dict(_hit)
                out["cached"] = True
                return out
        r = _inject.build(st, q, max_n=n, floor=floor, max_chars=chars,
                          channel=ch, group=gp, uid=ud, mode=mode,
                          client=_client_for(request, info),
                          include_ext=include_ext)
        if text:
            r["text"] = _inject.render(r)
        if _nocache:
            r["cached"] = False
        else:
            _inject_cache_put(_ck, dict(r))
        return r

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

    @app.get("/v1/stats", dependencies=[Depends(auth)])
    def stats() -> dict[str, Any]:
        return st.stats()

    @app.get("/v1/policy", dependencies=[Depends(auth)])
    def policy() -> dict[str, Any]:
        # 2026-12-08 T-406：这张表原先整表原样吐出。而专属令牌（_EXTRA_TOKENS）只认人、
        # 不降权，任何一个客户端 GET 一次就能把整库配置连同凭据拿走。实测证据：
        # 2026-12-08 之前 policy 里有一条 persona 的 Bearer 令牌，DSH/豆包/手机都能读到，
        # 拿到就能冒充她往 QQ 推消息。现在出口一律掩码：键名带这些提示词的只回 ***。
        # 要原值只能在容器里直接读库，不进 HTTP。
        _hide = ("token", "secret", "password", "passwd", "credential", "apikey", "api_key")
        got = st.db.policy()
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
        if key not in st.db.policy():
            raise HTTPException(
                status_code=400,
                detail="unknown policy key: %s（新键须先在 store._init_policy 默认表定义）" % key,
            )
        st.db.set_policy(key, value, note=note)
        return {"key": key, "value": value}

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

    # ---------------------------------------------------------------- MCP over HTTP
    @app.post("/mcp")
    async def mcp_endpoint(request: Request) -> JSONResponse:
        # 2026-12-08：MCP 原来只认主令牌（auth），改成 scoped + 必须是全权，
        # 这样发给客户端的单独一把 key（acl 里 full:true）也能连，还不会把
        # 只读某个 scope 的分区令牌放进来。
        _info = scoped(request)
        if not _info["full"]:
            raise HTTPException(403, "MCP 端点只接受全权令牌")
        try:
            payload = await request.json()
        except Exception:
            return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}, status_code=400)
        # 2026-12-06（T-238）：客户端没自报名字时，把浏览器标识认出来的品牌名
        # 塞进工具参数里的 client（只在原本空着的时候塞），这样检索留痕与写入来源
        # 都能落到具体程序上；认不出来就一个字段都不动，照旧记 unknown/mcp。
        try:
            _hint = _ua_client(request.headers.get("user-agent") or "")
            # 2026-12-06（T-251）：专属钥匙上的名字最权威。CodeBuddy 会在参数里
            # 自报 "claude-code"（它是 Claude Code 改的），照它记就和日志对不上。
            _tokc = _alias(getattr(getattr(request, "state", None), "mnemo_client", "") or "")
            if _hint or _tokc:
                _items = payload if isinstance(payload, list) else [payload]
                for _it in _items:
                    if isinstance(_it, dict) and _it.get("method") == "tools/call":
                        _args = (_it.get("params") or {}).get("arguments") or {}
                        if not isinstance(_args, dict):
                            continue
                        if _tokc:
                            _self = str(_args.get("client") or _args.get("source") or "").strip()
                            if _self != _tokc:
                                log.info("mcp 客户端自报 %r，按专属钥匙改记为 %s",
                                         _self[:24], _tokc)
                            _args["client"] = _tokc
                            # T-251 补：memory_write 的署名参数叫 source，不是 client
                            _args["source"] = _tokc
                        elif not str(_args.get("client") or "").strip():
                            _args["client"] = _hint
                            log.info("mcp 客户端没自报名字，按浏览器标识记为 %s", _hint)
                        # 2026-12-06（T-252）：没有专属钥匙的端，自报的 client/source 也要
                        # 过一遍合法性检查，否则整段话会被当成端名写进库。
                        for _k in ("client", "source"):
                            _v = str(_args.get(_k) or "").strip()
                            if _v:
                                _cv = _clean_source(_v, "")
                                if _cv != _v:
                                    log.info("mcp 参数 %s 不合格，改记为 %s", _k, _cv or _who)
                                    _args[_k] = _cv or _who
            # 2026-12-06（T-244）：不论调的是哪个工具，都留一行「谁调了什么」。
            # 原来只有 memory_recall 写 recall_trace，客户端改用 memory_search /
            # memory_get 时，页面上完全看不见它在用库（21:15 那次就是这样）。
            _ua = (request.headers.get("user-agent") or "-")[:60]
            _who = (_tokc or _hint or _alias(request.headers.get("x-mnemo-client") or "")
                    or client_of(request))
            for _it in (payload if isinstance(payload, list) else [payload]):
                if not isinstance(_it, dict):
                    continue
                _m = _it.get("method")
                if _m == "tools/call":
                    _nm = str((_it.get("params") or {}).get("name") or "?")
                    log.info("mcp-tool name=%s client=%s ua=%r", _nm, _who, _ua)
                elif _m in ("initialize", "tools/list"):
                    log.info("mcp-handshake method=%s client=%s ua=%r", _m, _who, _ua)
        except Exception:
            log.exception("mcp 端名兜底失败（不影响请求本身）")
        resp = handle_rpc(st, payload)
        headers = {"Mcp-Session-Id": request.headers.get("mcp-session-id") or "mnemo-stdio"}
        if resp is None:
            return JSONResponse({}, status_code=202, headers=headers)
        return JSONResponse(resp, headers=headers)

    @app.get("/mcp")
    def mcp_get(request: Request) -> JSONResponse:
        """Streamable HTTP 规范里 GET 是"服务端主动推送流"的可选能力。

        mnemo 不提供服务端推送，因此对想要 SSE 流的客户端直接回 405，
        客户端会退回到纯 POST 模式；浏览器直接访问仍能看到端点说明。
        """
        if "text/event-stream" in (request.headers.get("accept") or ""):
            return JSONResponse(
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32000, "message": "GET stream not supported"}},
                status_code=405,
                headers={"Allow": "POST"},
            )
        return JSONResponse({"transport": "streamable-http", "protocolVersion": "2025-06-18",
                             "tools": [t["name"] for t in TOOLS],
                             "hint": "POST JSON-RPC 到本端点；或使用 stdio: python -m mnemo.cli mcp"})

    return app


app = None  # uvicorn 用工厂函数启动：uvicorn mnemo.api:create_app --factory


def main() -> None:  # 直接 python -m mnemo.api 时也能起
    import uvicorn

    settings = Settings.from_env()
    logging.basicConfig(level=getattr(logging, settings.log_level.upper(), logging.INFO))
    uvicorn.run(create_app(settings), host=settings.host, port=settings.port, log_level=settings.log_level.lower())


if __name__ == "__main__":
    main()
